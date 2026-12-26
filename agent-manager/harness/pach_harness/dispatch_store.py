"""Tenant-scoped reservations and transactional outbox for the local pilot."""

import json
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


def _execution(value: dict, delivery_id: str) -> str:
    """Keep only the typed broker receipt. The broker verifies the active policy digest."""
    if type(value) is not dict:
        raise ValueError("Expected a broker execution receipt")
    receipt = value.copy()
    if (receipt.keys() != {"delivery_id", "sandbox_id", "deleted", "policy_sha256", "result"}
            or type(receipt["delivery_id"]) is not str or receipt["delivery_id"] != delivery_id
            or type(receipt["sandbox_id"]) is not str
            or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]{0,127}", receipt["sandbox_id"])
            or receipt["deleted"] is not True
            or type(receipt["policy_sha256"]) is not str
            or not re.fullmatch("[a-f0-9]{64}", receipt["policy_sha256"])
            or type(receipt["result"]) is not dict):
        raise ValueError("Invalid broker execution receipt")
    result = receipt["result"].copy()
    if (result.keys() != {"decision", "shortfall_m"}
            or type(result["decision"]) is not str or result["decision"] != "HOLD"
            or type(result["shortfall_m"]) is not int or result["shortfall_m"] != 100):
        raise ValueError("Unexpected capacity result")
    receipt["result"] = result
    return json.dumps(receipt, sort_keys=True, separators=(",", ":"))


def _append_only(db, table, state=None):
    # Only schema constants are interpolated. Audit inserts share the caller's transaction.
    for op in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER {table}_no_{op} BEFORE {op} ON {table}
                       BEGIN SELECT RAISE(ABORT, 'append-only dispatch record'); END""")
    if state:
        db.execute(f"""CREATE TRIGGER {table}_audit AFTER INSERT ON {table}
                       BEGIN INSERT INTO dispatch_events (tenant, dispatch_id, state)
                             VALUES (NEW.tenant, NEW.dispatch_id, '{state}'); END""")


def _initialize(db, ledger_id, initialize):
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    fresh = app == version == 0 and not tables
    if initialize and not fresh:
        raise ValueError("Dispatch ledger already exists")
    if ledger_id is not None and not initialize and version < 3:
        raise ValueError("Missing pinned dispatch ledger")
    if fresh:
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
        version = 1
    elif (app != _APPLICATION_ID or version not in (1, 2, 3, 4)
          or not {"dispatches", "reservations", "dispatch_events"} <= tables):
        raise ValueError("Incompatible dispatch database")

    # Version 1 already has the stable worker receipts. Keep them through the upgrade.
    if version == 1:
        db.execute("""CREATE TABLE dispatch_outbox (
            tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL, delivery_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY (tenant, dispatch_id),
            FOREIGN KEY (tenant, dispatch_id) REFERENCES reservations (tenant, dispatch_id))""")
        db.execute("""CREATE TABLE dispatch_claims (
            tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL,
            PRIMARY KEY (tenant, dispatch_id),
            FOREIGN KEY (tenant, dispatch_id) REFERENCES dispatch_outbox (tenant, dispatch_id))""")
        _append_only(db, "dispatch_outbox", "released")
        _append_only(db, "dispatch_claims", "claimed")
        version = 2
    elif not {"dispatch_outbox", "dispatch_claims"} <= tables:
        raise ValueError("Incomplete dispatch database")

    if version == 2:
        # Only a fresh, explicitly initialized file can acquire a pinned identity.
        db.execute("""CREATE TABLE dispatch_ledger (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), ledger_id TEXT,
            generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0))""")
        db.execute("INSERT INTO dispatch_ledger VALUES (1, ?, 0)", (ledger_id,))
        version = 3
    elif "dispatch_ledger" not in tables:
        raise ValueError("Missing dispatch ledger identity")

    if version == 3:
        db.execute("""CREATE TABLE dispatch_completions (
            tenant TEXT NOT NULL, dispatch_id TEXT NOT NULL, execution TEXT NOT NULL,
            PRIMARY KEY (tenant, dispatch_id),
            FOREIGN KEY (tenant, dispatch_id) REFERENCES dispatch_claims (tenant, dispatch_id))""")
        _append_only(db, "dispatch_completions", "completed")
        db.execute("PRAGMA user_version = 4")
    elif "dispatch_completions" not in tables:
        raise ValueError("Missing dispatch completion records")

    # Reject a partial upgrade that would permit unrecorded or mutable grants.
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for table in ("dispatches", "reservations", "dispatch_outbox", "dispatch_claims",
                  "dispatch_completions", "dispatch_events"):
        required = {f"{table}_no_UPDATE", f"{table}_no_DELETE"}
        if table != "dispatch_events":
            required.add(f"{table}_audit")
        if not required <= triggers:
            raise ValueError("Incomplete dispatch audit schema")

    identity = db.execute(
        "SELECT ledger_id, generation FROM dispatch_ledger WHERE singleton=1").fetchone()
    if identity is None or identity["ledger_id"] != ledger_id:
        raise ValueError("Dispatch ledger identity mismatch")
    if ledger_id is None:
        return None  # Unpinned offline stores support multiple concurrent writers.
    if not initialize and identity["generation"] < 1:
        raise ValueError("Missing dispatch writer generation")
    updated = db.execute("UPDATE dispatch_ledger SET generation=generation+1 WHERE singleton=1")
    if updated.rowcount != 1:
        raise ValueError("Unable to acquire dispatch ledger")
    return ledger_id, identity["generation"] + 1


def _connect(path, ledger_id, initialize):
    if type(initialize) is not bool or (initialize and ledger_id is None):
        raise ValueError("Explicit initialization requires a ledger identity")
    pinned = ledger_id is not None
    if pinned and (type(ledger_id) is not str or not re.fullmatch("[a-f0-9]{32}", ledger_id)
                   or str(path) == ":memory:"):
        raise ValueError("Expected a persistent ledger and a 32-character lowercase hex ID")
    try:
        if str(path) != ":memory:":
            path = Path(path)
            if initialize or not pinned:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                flags = os.O_CREAT | os.O_RDWR | (os.O_EXCL if initialize else 0)
                os.close(os.open(path, flags, 0o600))
            if pinned:
                # SQLite's default connection mode creates a new database if the volume is lost.
                path = path.absolute().as_uri() + "?mode=rw"
        return sqlite3.connect(path, uri=pinned, check_same_thread=False, timeout=10)
    except (OSError, sqlite3.DatabaseError) as exc:
        raise ValueError("Unable to open dispatch ledger") from exc


class DispatchStore:
    """A pinned startup replaces the previous writer on the same SQLite file."""

    def __init__(self, path: str | Path, *, ledger_id: str | None = None, initialize=False):
        self._lock = Lock()
        self._writer = None
        self._db = _connect(path, ledger_id, initialize)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            with self._write():
                self._writer = _initialize(self._db, ledger_id, initialize)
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
                if self._writer is not None:
                    # Take the SQLite write lock before checking ownership. A replacement
                    # cannot advance the generation between this check and commit.
                    owner = self._db.execute("""
                        SELECT 1 FROM dispatch_ledger
                        WHERE singleton=1 AND ledger_id=? AND generation=?""", self._writer)
                    if owner.fetchone() is None:
                        raise ValueError("Stale dispatch ledger writer")
                yield
        except sqlite3.IntegrityError as exc:
            raise ValueError("Dispatch constraint rejected the operation") from exc

    def _lookup(self, b):
        row = self._db.execute("""
            SELECT d.*, r.reservation_id, o.delivery_id, c.dispatch_id IS NOT NULL AS claimed,
                   done.execution
            FROM dispatches d
            LEFT JOIN reservations r USING (tenant, dispatch_id)
            LEFT JOIN dispatch_outbox o USING (tenant, dispatch_id)
            LEFT JOIN dispatch_claims c USING (tenant, dispatch_id)
            LEFT JOIN dispatch_completions done USING (tenant, dispatch_id)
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

    def release(self, binding: dict, receipt: dict) -> dict:
        """Enqueue once after the manager verifies PPS provenance and reads the receipt."""
        b = _binding(binding)
        if type(receipt) is not dict:
            raise ValueError("Expected a reservation receipt")
        supplied = receipt.copy()
        reservation = supplied.pop("reservation_id", None)
        if type(reservation) is not str or _binding(supplied) != b:
            raise ValueError("Invalid reservation receipt")
        with self._write():
            row = self._lookup(b)
            if row["reservation_id"] != reservation:
                raise ValueError("Unrecognized reservation")
            delivery = row["delivery_id"]
            if delivery is None:
                delivery = uuid4().hex
                result = self._db.execute("INSERT INTO dispatch_outbox VALUES (?, ?, ?)",
                                          (b["tenant"], b["dispatch_id"], delivery))
                if result.rowcount != 1:
                    raise ValueError("Dispatch was not released")
        return {"state": "released", "delivery_id": delivery}

    def _released(self, b, reservation_id, delivery_id):
        row = self._lookup(b)
        if row["delivery_id"] is None:
            raise ValueError("Dispatch has not been released")
        for field, value in (("reservation_id", reservation_id), ("delivery_id", delivery_id)):
            if (type(value) is not str or not re.fullmatch("[a-f0-9]{32}", value)
                    or value != row[field]):
                raise ValueError("Claim does not match released dispatch")
        return row

    def claim(self, binding: dict, reservation_id: str, delivery_id: str, /) -> dict:
        """Grant a delivery once. A lost reply requires reconciliation, never a new grant."""
        b = _binding(binding)
        with self._write():
            row = self._released(b, reservation_id, delivery_id)
            granted = not row["claimed"]
            if granted:
                result = self._db.execute("INSERT INTO dispatch_claims VALUES (?, ?)",
                                          (b["tenant"], b["dispatch_id"]))
                if result.rowcount != 1:
                    raise ValueError("Delivery claim was not recorded")
        return {"delivery_id": row["delivery_id"], "claimed": granted}

    def complete(self, binding: dict, reservation_id: str, delivery_id: str, execution: dict) -> dict:
        """Record one confirmed execution. An incomplete claim never becomes runnable again."""
        b = _binding(binding)
        with self._write():
            row = self._released(b, reservation_id, delivery_id)
            if not row["claimed"]:
                raise ValueError("Delivery has not been claimed")
            encoded = _execution(execution, delivery_id)
            if row["execution"] is None:
                inserted = self._db.execute("INSERT INTO dispatch_completions VALUES (?, ?, ?)",
                                            (b["tenant"], b["dispatch_id"], encoded))
                if inserted.rowcount != 1:
                    raise ValueError("Completion was not recorded")
            elif row["execution"] != encoded:
                raise ValueError("Conflicting execution receipt")
        return {"state": "completed", "delivery_id": delivery_id}

    def inspect(self, binding: dict) -> dict:
        b = _binding(binding)
        with self._lock:
            row = self._lookup(b)
        reservation = row["reservation_id"]
        released = row["delivery_id"] is not None
        state = "reserved" if reservation else "bound"
        if released:
            state = "claimed" if row["claimed"] else "released"
        result = {"state": state, "reservations": int(reservation is not None),
                  "deliveries": int(released), "claims": row["claimed"],
                  "receipt": dict(b, reservation_id=reservation) if reservation else None}
        if row["execution"] is not None:
            result.update(state="completed", execution=json.loads(row["execution"]))
        return result
