"""Durable call identities for the local pilot. Never retry an unresolved intent."""

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4


def _canonical(value: dict) -> str:
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if not isinstance(value, dict) or json.loads(encoded) != value:
            raise ValueError
        return encoded
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Expected a JSON object with string keys") from None


class Journal:
    """One dedicated SQLite file. IDs and receipt metadata must come from the host."""

    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = Lock()
        self._db = sqlite3.connect(path, isolation_level="IMMEDIATE", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1):
                    raise RuntimeError("Unsupported call journal version")
                if version == 0:
                    self._db.execute("""
                        CREATE TABLE call_events (
                            seq INTEGER PRIMARY KEY,
                            tenant TEXT NOT NULL, run_id TEXT NOT NULL, call_id TEXT NOT NULL,
                            actor TEXT NOT NULL, tool TEXT NOT NULL, args_sha256 TEXT NOT NULL,
                            delivery_id TEXT NOT NULL, at TEXT NOT NULL,
                            status TEXT NOT NULL CHECK (status IN
                                ('intent','completed','unknown','cached','blocked')),
                            receipt TEXT,
                            CHECK ((status='completed') = (receipt IS NOT NULL))
                        )""")
                    self._db.execute("""CREATE UNIQUE INDEX one_intent ON call_events
                        (tenant, run_id, call_id) WHERE status='intent'""")
                    self._db.execute("""CREATE UNIQUE INDEX one_outcome ON call_events
                        (tenant, run_id, call_id) WHERE status IN ('completed','unknown')""")
                    self._db.execute("PRAGMA user_version = 1")
        except Exception:
            self.close()
            raise

    def invoke(self, tenant: str, run_id: str, actor: str, call_id: str, tool: str,
               args: dict, function: Callable[[], dict]) -> dict:
        """Commit intent before calling the host. Only a saved receipt permits reuse."""
        key = (tenant, run_id, call_id)
        for value in (*key, actor, tool):
            if not isinstance(value, str) or not value.strip() or not value.isprintable():
                raise ValueError("Expected nonempty printable call identifiers")
        digest = hashlib.sha256(_canonical(args).encode()).hexdigest()
        delivery = uuid4().hex
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            prior = self._db.execute("""
                SELECT actor, tool, args_sha256, receipt FROM call_events
                WHERE tenant=? AND run_id=? AND call_id=?
                  AND status IN ('intent','completed','unknown')
                ORDER BY seq DESC LIMIT 1""", key).fetchone()
            if prior is None:
                status = "intent"
            elif prior[:3] != (actor, tool, digest):
                raise ValueError("Call ID already bound to a different actor, tool or arguments")
            else:
                status = "cached" if prior["receipt"] is not None else "blocked"
            self._db.execute("""
                INSERT INTO call_events
                    (tenant, run_id, call_id, actor, tool, args_sha256, delivery_id, at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*key, actor, tool, digest, delivery, datetime.now(UTC).isoformat(), status))

        if status == "blocked":
            raise RuntimeError("Call in flight or outcome unknown. Reconcile before retrying.")
        if status == "cached":
            return json.loads(prior["receipt"])

        # Never hold a database transaction or thread lock during remote work.
        # A process exit here leaves an intent that cannot be claimed a second time.
        try:
            receipt = _canonical(function())
        except Exception:
            self._finish(key, delivery, "unknown", None)
            raise RuntimeError("Call outcome unknown. Reconcile before retrying.") from None
        self._finish(key, delivery, "completed", receipt)
        return json.loads(receipt)

    def _finish(self, key, delivery, status, receipt):
        # The original delivery owns the intent permanently, even across restarts.
        with self._lock, self._db:
            count = self._db.execute("""
                INSERT INTO call_events
                    (tenant, run_id, call_id, actor, tool, args_sha256, delivery_id, at, status, receipt)
                SELECT tenant, run_id, call_id, actor, tool, args_sha256, delivery_id, ?, ?, ?
                FROM call_events WHERE tenant=? AND run_id=? AND call_id=?
                  AND status='intent' AND delivery_id=?""",
                (datetime.now(UTC).isoformat(), status, receipt, *key, delivery)).rowcount
            if count != 1:
                raise RuntimeError("Lost call ownership. Reconcile before retrying.")

    def events(self, tenant: str, run_id: str) -> list[dict]:
        """Return the run's ordered delivery history without either message body."""
        with self._lock:
            rows = self._db.execute("""
                SELECT at, call_id, actor, tool, args_sha256, delivery_id, status
                FROM call_events WHERE tenant=? AND run_id=? ORDER BY seq""", (tenant, run_id))
            return [dict(row, seq=i) for i, row in enumerate(rows, 1)]

    def _completed(self, tenant: str, run_id: str) -> list[dict]:
        """Private restart check. Never expose receipt bodies via the event feed."""
        with self._lock:
            rows = self._db.execute("""
                SELECT c.call_id, c.actor, c.tool, c.args_sha256, c.receipt, i.seq AS intent
                FROM call_events c LEFT JOIN call_events i
                  ON i.tenant=c.tenant AND i.run_id=c.run_id AND i.call_id=c.call_id
                 AND i.delivery_id=c.delivery_id AND i.actor=c.actor AND i.tool=c.tool
                 AND i.args_sha256=c.args_sha256 AND i.status='intent' AND i.seq<c.seq
                WHERE c.tenant=? AND c.run_id=? AND c.status='completed'
                ORDER BY c.seq""", (tenant, run_id))
            results = []
            for row in rows:
                if row["intent"] is None:
                    raise RuntimeError("Call receipt lacks a matching intent")
                results.append(dict(row))
            return results

    def close(self) -> None:
        with self._lock:
            self._db.close()
