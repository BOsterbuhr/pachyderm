"""Local run checkpoints and public events, committed together in SQLite."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def _encode(value: dict, field: str) -> str:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object")
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must contain only JSON values") from exc
    # Reject silent conversions, e.g. integer keys becoming strings.
    if json.loads(encoded) != value:
        raise ValueError(f"{field} must contain only JSON values and string keys")
    return encoded


class Store:
    """Use one instance per thread. Version 0 is the initial checkpoint."""

    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Set permissions at creation, leaving existing file modes alone.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, isolation_level="IMMEDIATE")
        try:
            self._db.executescript("""
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS tree_leases (
                    run_id TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY NOT NULL,
                    request_key TEXT UNIQUE NOT NULL,
                    spec TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    seq INTEGER NOT NULL,
                    at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
            """)
        except sqlite3.Error:
            self.close()
            raise

    def create(self, key: str, spec: dict, initial: dict) -> str:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a nonempty string")
        canonical = _encode(spec, "spec")
        with self._db:
            self._db.execute(
                """INSERT INTO runs (run_id, request_key, spec, state)
                   VALUES (?, ?, ?, ?) ON CONFLICT(request_key) DO NOTHING""",
                (str(uuid4()), key, canonical, _encode(initial, "initial")),
            )
            run_id, existing = self._db.execute(
                "SELECT run_id, spec FROM runs WHERE request_key = ?", (key,)
            ).fetchone()
            if existing != canonical:
                raise ValueError("key already used with a different spec")
            return run_id

    def load(self, run_id: str) -> tuple[int, dict]:
        row = self._db.execute(
            "SELECT version, state FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row[0], json.loads(row[1])

    def commit(self, run_id: str, expected_version: int, state: dict, event: dict,
               *, lease=None) -> int:
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected_version must be a nonnegative integer")
        payload = _encode(event, "event")
        if "seq" in event or "at" in event:
            raise ValueError("event fields seq and at are reserved")
        version = expected_version + 1
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT holder, expires FROM tree_leases WHERE run_id=?", (run_id,)
            ).fetchone()
            if row or lease is not None:
                if not row or row[0] != lease or row[1] <= time.time():
                    raise RuntimeError("Expired or superseded turn lease")
            cursor = self._db.execute(
                """UPDATE runs SET version = ?, state = ?
                   WHERE run_id = ? AND version = ?""",
                (version, _encode(state, "state"), run_id, expected_version),
            )
            if cursor.rowcount != 1:
                actual, _ = self.load(run_id)
                raise RuntimeError(f"stale checkpoint: expected {expected_version}, found {actual}")
            self._db.execute(
                "INSERT INTO events (run_id, seq, at, payload) VALUES (?, ?, ?, ?)",
                (run_id, version, datetime.now(UTC).isoformat(), payload),
            )
        return version

    def events(self, run_id: str) -> list[dict]:
        rows = self._db.execute(
            "SELECT seq, at, payload FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        )
        return [dict(json.loads(payload), seq=seq, at=at) for seq, at, payload in rows]

    def require_lease(self, run_id, version, holder):
        row = self._db.execute(
            """SELECT 1 FROM tree_leases l JOIN runs r USING(run_id)
               WHERE run_id=? AND r.version=? AND l.holder=? AND expires>?""",
            (run_id, version, holder, time.time())).fetchone()
        if not row:
            raise RuntimeError("Expired or superseded turn lease")

    @contextmanager
    def claim(self, run_id, version, duration=90):
        """Serialize local model turns. Always release a claim after commit or error."""
        holder = str(uuid4())
        with self._db:
            now = time.time()
            self._db.execute("DELETE FROM tree_leases WHERE run_id=? AND expires<=?", (run_id, now))
            claimed = self._db.execute(
                """INSERT OR IGNORE INTO tree_leases
                   SELECT run_id, ?, ? FROM runs WHERE run_id=? AND version=?""",
                (holder, now + duration, run_id, version)).rowcount == 1
        try:
            yield holder if claimed else None
        finally:
            if claimed:
                with self._db:
                    self._db.execute("DELETE FROM tree_leases WHERE run_id=? AND holder=?",
                                     (run_id, holder))

    def close(self) -> None:
        self._db.close()
