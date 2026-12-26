"""Local run checkpoints and public events, committed together in SQLite."""

import json
import math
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


_APP_ID = 0x50414D54  # PAMT


class TurnBudgetExhausted(ValueError):
    """All run-wide turns have been reserved, including interrupted attempts."""


def _initialize(db):
    """Upgrade existing checkpoints under the same write lock used to acquire leases."""
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (app, version) == (_APP_ID, 2):
        return
    _initialize_v1(db)
    db.execute("ALTER TABLE runs ADD COLUMN turn_limit INTEGER CHECK(turn_limit>0)")
    # Earlier trees allowed 10 actors with 20 steps each. Count their prior checkpoints.
    for run_id, spec in db.execute("SELECT run_id, spec FROM runs").fetchall():
        if "tree_v1" in json.loads(spec):
            db.execute("""UPDATE runs SET turn_limit=200, turn_generation=MAX(turn_generation,
                            version+EXISTS(SELECT 1 FROM tree_leases WHERE run_id=runs.run_id))
                          WHERE run_id=?""", (run_id,))
    db.execute("PRAGMA user_version=2")


def _initialize_v1(db):
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (app, version) == (_APP_ID, 1):
        return
    if app or version:
        raise ValueError("Unsupported checkpoint database")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables and tables != {"runs", "events", "tree_leases"}:
        raise ValueError("Expected a dedicated checkpoint database")
    if not tables:
        db.execute("""CREATE TABLE runs (
            run_id TEXT PRIMARY KEY NOT NULL, request_key TEXT UNIQUE NOT NULL,
            spec TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL)""")
        db.execute("""CREATE TABLE events (
            run_id TEXT NOT NULL REFERENCES runs(run_id), seq INTEGER NOT NULL,
            at TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (run_id, seq))""")
        db.execute("""CREATE TABLE tree_leases (
            run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
            holder TEXT NOT NULL, expires REAL NOT NULL)""")
    db.execute("ALTER TABLE runs ADD COLUMN turn_generation INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE tree_leases ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
    # Preserve ownership and deadlines through an upgrade, including abandoned turns.
    db.execute("""UPDATE tree_leases SET version =
                  (SELECT version FROM runs WHERE runs.run_id=tree_leases.run_id)""")
    db.execute("UPDATE runs SET turn_generation=1 WHERE run_id IN (SELECT run_id FROM tree_leases)")
    db.execute(f"PRAGMA application_id={_APP_ID}")
    db.execute("PRAGMA user_version=1")


def _deadline(now, duration):
    if type(duration) not in (int, float):
        raise ValueError("Expected a numeric lease duration")
    try:
        expires = now + duration
    except OverflowError:
        raise ValueError("Lease duration out of range") from None
    if not math.isfinite(expires):
        raise ValueError("Expected a finite lease duration")
    return expires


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
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                _initialize(self._db)
        except Exception:
            self.close()
            raise

    def create(self, key: str, spec: dict, initial: dict, *, turn_limit=None) -> str:
        if turn_limit is not None and (type(turn_limit) is not int or not 1 <= turn_limit < 2**63):
            raise ValueError("Invalid turn budget")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a nonempty string")
        canonical = _encode(spec, "spec")
        with self._db:
            self._db.execute(
                """INSERT INTO runs (run_id, request_key, spec, state, turn_limit)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_key) DO NOTHING""",
                (str(uuid4()), key, canonical, _encode(initial, "initial"), turn_limit),
            )
            run_id, existing, limit = self._db.execute(
                "SELECT run_id, spec, turn_limit FROM runs WHERE request_key = ?", (key,)
            ).fetchone()
            if existing != canonical or limit != turn_limit:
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
        checkpoint = _encode(state, "state")
        payload = _encode(event, "event")
        if "seq" in event or "at" in event:
            raise ValueError("event fields seq and at are reserved")
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if lease is not None:
                self.require_lease(run_id, expected_version, lease)
            elif self._db.execute(
                    "SELECT 1 FROM runs WHERE run_id=? AND (turn_generation>0 OR turn_limit IS NOT NULL)",
                    (run_id,)
            ).fetchone():
                raise RuntimeError("A managed turn requires its lease")
            return self._save(run_id, expected_version, checkpoint, payload)

    def _save(self, run_id, expected_version, checkpoint, payload):
        """Within a write transaction, publish state, log the event and retire the turn."""
        version = expected_version + 1
        cursor = self._db.execute(
            "UPDATE runs SET version=?, state=? WHERE run_id=? AND version=?",
            (version, checkpoint, run_id, expected_version))
        if cursor.rowcount != 1:
            actual, _ = self.load(run_id)
            raise RuntimeError(f"stale checkpoint: expected {expected_version}, found {actual}")
        self._db.execute("INSERT INTO events (run_id, seq, at, payload) VALUES (?, ?, ?, ?)",
                         (run_id, version, datetime.now(UTC).isoformat(), payload))
        self._db.execute("DELETE FROM tree_leases WHERE run_id=?", (run_id,))
        return version

    def _interrupt(self, run_id, stop):
        """Trusted local control only. Never run model or external work under this lock."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            version, state = self.load(run_id)
            event = stop(state)
            if event is None:
                return False
            self._save(run_id, version, _encode(state, "state"), _encode(event, "event"))
            return True

    def remaining(self, run_id):
        """Remaining shared reservations, or None for an unbudgeted checkpoint."""
        row = self._db.execute("SELECT turn_limit-turn_generation FROM runs WHERE run_id=?",
                               (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return None if row[0] is None else max(0, row[0])

    def events(self, run_id: str) -> list[dict]:
        rows = self._db.execute(
            "SELECT seq, at, payload FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        )
        return [dict(json.loads(payload), seq=seq, at=at) for seq, at, payload in rows]

    def require_lease(self, run_id, version, holder):
        row = self._db.execute(
            """SELECT l.expires FROM tree_leases l JOIN runs r USING(run_id)
               WHERE run_id=? AND l.version=? AND r.version=l.version AND l.holder=?""",
            (run_id, version, holder)).fetchone()
        if row is None or row[0] <= time.time():
            raise RuntimeError("Expired or superseded turn lease")

    def acquire(self, run_id, version, duration=90):
        """Reserve one checkpoint version. A crash leaves the lease until its deadline."""
        if type(version) is not int or version < 0:
            raise ValueError("Invalid turn version")
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            now = time.time()
            expires = _deadline(now, duration)
            row = self._db.execute("""
                SELECT turn_generation, turn_limit FROM runs WHERE run_id=? AND version=?
                AND NOT EXISTS (SELECT 1 FROM tree_leases WHERE run_id=? AND expires>?)""",
                (run_id, version, run_id, now)).fetchone()
            if row is None:
                return None
            # Charge when reserving the turn, before any model work. A dead process
            # must not allow another model call beyond the configured run limit.
            if row[1] is not None and row[0] >= row[1]:
                raise TurnBudgetExhausted("Shared turn budget exhausted")
            generation = row[0] + 1
            holder = f"{generation}:{uuid4().hex}"
            self._db.execute("UPDATE runs SET turn_generation=? WHERE run_id=?",
                             (generation, run_id))
            self._db.execute("""
                INSERT INTO tree_leases (run_id, holder, expires, version) VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET holder=excluded.holder,
                    expires=excluded.expires, version=excluded.version""",
                (run_id, holder, expires, version))
        return holder

    def renew(self, run_id, version, holder, duration=90):
        """Only the current owner may extend a still-live turn."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self.require_lease(run_id, version, holder)
            now = time.time()
            expires = _deadline(now, duration)
            if expires <= now:
                raise ValueError("Renewal requires a positive duration")
            changed = self._db.execute("""
                UPDATE tree_leases SET expires=MAX(expires, ?)
                WHERE run_id=? AND holder=? AND version=? AND expires>?""",
                (expires, run_id, holder, version, now))
            if changed.rowcount != 1:
                raise RuntimeError("Expired or superseded turn lease")

    def release(self, run_id, holder):
        """Late cleanup from an old process cannot evict its successor."""
        with self._db:
            result = self._db.execute("DELETE FROM tree_leases WHERE run_id=? AND holder=?",
                                      (run_id, holder))
        return result.rowcount == 1

    @contextmanager
    def claim(self, run_id, version, duration=90):
        holder = self.acquire(run_id, version, duration)
        try:
            yield holder
        finally:
            if holder is not None:
                self.release(run_id, holder)

    def close(self) -> None:
        self._db.close()
