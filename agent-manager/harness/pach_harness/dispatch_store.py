"""Tenant-scoped dispatch identity and worker reservations for the local pilot."""

import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import uuid4


_APPLICATION_ID = 0x50414D44  # PAMD
_IDS = {"dispatch_id", "attempt_id", "input_commit", "spec_commit"}
_LABELS = {"tenant", "project"}
_FIELDS = _IDS | _LABELS | {"schema", "packet_sha256"}
_DNS = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _binding(value: dict) -> dict:
    if type(value) is not dict:
        raise ValueError("Expected a dispatch binding")
    b = value.copy()
    if (b.keys() != _FIELDS or type(b["schema"]) is not int or b["schema"] != 1
            or any(type(b[k]) is not str for k in _FIELDS - {"schema"})
            or any(not _DNS.fullmatch(b[k]) for k in _LABELS)
            or any(not re.fullmatch("[a-f0-9]{32}", b[k]) for k in _IDS)
            or not re.fullmatch("[a-f0-9]{64}", b["packet_sha256"])):
        raise ValueError("Invalid dispatch binding")
    return b


def _append_only(db, table, state=None):
    # Only schema constants are interpolated. Audit inserts share the caller's transaction.
    for op in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER {table}_no_{op} BEFORE {op} ON {table}
                       BEGIN SELECT RAISE(ABORT, 'append-only dispatch record'); END""")
    if state:
        db.execute(f"""CREATE TRIGGER {table}_audit AFTER INSERT ON {table}
                       BEGIN INSERT INTO dispatch_events (tenant, dispatch_id, state)
                             VALUES (NEW.tenant, NEW.dispatch_id, '{state}'); END""")


def _initialize(db):
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if app == version == 0 and not tables:
        db.execute("""CREATE TABLE dispatches (
            tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL, schema INTEGER NOT NULL CHECK(schema=1),
            project TEXT NOT NULL, attempt_id TEXT NOT NULL, input_commit TEXT NOT NULL,
            spec_commit TEXT NOT NULL, packet_sha256 TEXT NOT NULL,
            PRIMARY KEY (tenant, dispatch_id), UNIQUE (tenant, attempt_id),
            UNIQUE (project, input_commit))""")
        db.execute("""CREATE TABLE reservations (
            tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL, reservation_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY (tenant, dispatch_id),
            FOREIGN KEY (tenant, dispatch_id) REFERENCES dispatches (tenant, dispatch_id))""")
        db.execute("""CREATE TABLE dispatch_events (
            seq INTEGER PRIMARY KEY, tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL,
            state TEXT NOT NULL, at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            UNIQUE (tenant, dispatch_id, state),
            FOREIGN KEY (tenant, dispatch_id) REFERENCES dispatches (tenant, dispatch_id))""")
        _append_only(db, "dispatch_events")
        _append_only(db, "dispatches", "bound")
        _append_only(db, "reservations", "reserved")
        db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
        db.execute("PRAGMA user_version = 1")
    elif (app != _APPLICATION_ID or version != 1
          or not {"dispatches", "reservations", "dispatch_events"} <= tables):
        raise ValueError("Incompatible dispatch database")


class DispatchStore:
    """One dedicated database. All methods finish their transactions before returning."""

    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            with self._write():
                _initialize(self._db)
        except sqlite3.DatabaseError as exc:
            self.close()
            raise ValueError("Unable to open dispatch database") from exc
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self):
        try:
            with self._lock, self._db:
                self._db.execute("BEGIN IMMEDIATE")
                yield
        except sqlite3.IntegrityError as exc:
            raise ValueError("Dispatch constraint rejected the operation") from exc

    def _lookup(self, b):
        row = self._db.execute("""
            SELECT d.*, r.reservation_id FROM dispatches d
            LEFT JOIN reservations r USING (tenant, dispatch_id)
            WHERE d.tenant=:tenant AND d.dispatch_id=:dispatch_id""", b).fetchone()
        if row is None or any(row[k] != b[k] for k in _FIELDS):
            raise ValueError("Unrecognized dispatch binding")
        return row

    def bind(self, binding: dict) -> dict:
        """Pin the attempt and its exact input before any upload."""
        b = _binding(binding)
        with self._write():
            self._db.execute("""
                INSERT INTO dispatches (schema, tenant, project, dispatch_id, attempt_id,
                                        input_commit, spec_commit, packet_sha256)
                VALUES (:schema, :tenant, :project, :dispatch_id, :attempt_id,
                        :input_commit, :spec_commit, :packet_sha256)
                ON CONFLICT (tenant, dispatch_id) DO NOTHING""", b)
            self._lookup(b)
        return {"state": "bound"}

    def register(self, binding: dict) -> dict:
        b = _binding(binding)
        with self._write():
            reservation = self._lookup(b)["reservation_id"]
            if reservation is None:
                reservation = uuid4().hex
                self._db.execute("INSERT INTO reservations VALUES (?, ?, ?)",
                                 (b["tenant"], b["dispatch_id"], reservation))
        return dict(b, reservation_id=reservation)

    def inspect(self, binding: dict) -> dict:
        b = _binding(binding)
        with self._lock:
            reservation = self._lookup(b)["reservation_id"]
        return {"state": "reserved" if reservation else "bound",
                "reservations": int(reservation is not None), "deliveries": 0, "claims": 0,
                "receipt": dict(b, reservation_id=reservation) if reservation else None}
