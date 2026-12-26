"""Offline migration of a pinned, read-only SQLite v4 snapshot to an empty scope.

Quiesce the old listener first and retire its writer independently. Supply
a separately trusted digest of a cold copy, never a live database. Keep the
copy and its digest for reconciliation, including after an uncertain commit.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import UUID

from .dispatch_store import _APPLICATION_ID, _binding, _execution, _initialize


_LIMIT = 64 * 1024 * 1024
_STATES = ("bound", "reserved", "released", "claimed", "completed")
_SCHEMA = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"


class DispatchImportError(RuntimeError):
    """Only fixed messages. Verify the target before assuming rollback."""


def _require(condition):
    if not condition:
        raise DispatchImportError("Invalid dispatch migration")


def _uuid(value):
    _require(type(value) is str and re.fullmatch("[a-f0-9]{32}", value))
    return UUID(value)


@dataclass(frozen=True)
class _Record:
    binding: dict
    reservation: UUID | None
    delivery: UUID | None
    claimed: bool
    execution: str | None
    events: tuple


def _records(raw, ledger_id, tenant, project):
    # Never open the source through SQLite. An in-memory copy prevents journal
    # recovery, file creation and schema checks from touching the source.
    with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(":memory:")) as ref:
        db.deserialize(raw)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        _require(db.execute("PRAGMA application_id").fetchone() == (_APPLICATION_ID,))
        _require(db.execute("PRAGMA user_version").fetchone() == (4,))
        ref.row_factory = sqlite3.Row
        _initialize(ref, ledger_id, True)
        ref.row_factory = None
        _require(db.execute(_SCHEMA).fetchall() == ref.execute(_SCHEMA).fetchall())
        _require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
        _require(db.execute("PRAGMA foreign_key_check").fetchone() is None)
        owner, = db.execute("SELECT ledger_id, generation FROM dispatch_ledger").fetchall()
        _require(owner[0] == ledger_id and 1 <= owner[1] < 2**63 - 3)
        history = {}
        for index, row in enumerate(db.execute("SELECT * FROM dispatch_events ORDER BY seq"), 1):
            seq, scope, key, state, stamp = row
            _require(index == seq and scope == tenant)
            _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", stamp))
            history.setdefault(key, []).append((seq, state, datetime.fromisoformat(stamp)))

        records = []
        db.row_factory = sqlite3.Row
        for row in db.execute("""
            SELECT d.*, r.reservation_id, o.delivery_id, c.dispatch_id IS NOT NULL AS claimed, done.execution
              FROM dispatches d
              LEFT JOIN reservations r USING (tenant, dispatch_id)
              LEFT JOIN dispatch_outbox o USING (tenant, dispatch_id)
              LEFT JOIN dispatch_claims c USING (tenant, dispatch_id)
              LEFT JOIN dispatch_completions done USING (tenant, dispatch_id)
              ORDER BY d.dispatch_id"""):
            binding = dict(row)
            rid, did = binding.pop("reservation_id"), binding.pop("delivery_id")
            claimed, execution = bool(binding.pop("claimed")), binding.pop("execution")
            _binding(binding)
            _require((binding["tenant"], binding["project"]) == (tenant, project))
            if execution is not None:
                _require(_execution(json.loads(execution), did) == execution)
            events = tuple(history.pop(binding["dispatch_id"]))
            count = 1 + (rid is not None) + (did is not None) + claimed + (execution is not None)
            _require(tuple(item[1] for item in events) == _STATES[:count])
            records.append(_Record(binding, _uuid(rid) if rid is not None else None,
                                   _uuid(did) if did is not None else None, claimed, execution, events))
        _require(records and not history)
        return owner[1], records


@contextmanager
def _cold_copy(source, digest):
    """Hold the rollback journal's PENDING and RESERVED bytes through commit."""
    path = Path(source)
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    directory = path.parent.stat()
    _require(directory.st_uid == os.getuid() and stat.S_IMODE(directory.st_mode) == 0o700)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        fd = stream.fileno()
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                 and stat.S_IMODE(info.st_mode) == 0o400 and 100 <= info.st_size <= _LIMIT)
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 2, 0x40000000)

        def check():
            now = path.lstat()
            _require(os.path.samestat(info, now) and now.st_size == info.st_size
                     and now.st_ctime_ns == info.st_ctime_ns and now.st_mtime_ns == info.st_mtime_ns)
            _require(not any(os.path.lexists(str(path) + ext) for ext in ("-wal", "-shm", "-journal")))

        check()
        raw = stream.read(_LIMIT + 1)
        _require(len(raw) == info.st_size and hashlib.sha256(raw).hexdigest() == digest)
        _require(raw[:16] == b"SQLite format 3\0" and raw[18:20] == b"\1\1" and raw[24:28] == raw[92:96])
        page = int.from_bytes(raw[16:18], "big")
        _require((65536 if page == 1 else page) * int.from_bytes(raw[28:32], "big") == len(raw))
        yield raw, check


def _insert(cur, statement, args):
    cur.execute(statement, args)
    _require(cur.rowcount == 1)


def _restore(cur, rec):
    b = rec.binding
    scope = b["tenant"], b["project"]
    binding = json.dumps(b, sort_keys=True, separators=(",", ":"))
    pin = hashlib.sha256(binding.encode()).hexdigest()
    attempt = UUID(b["attempt_id"])
    cur.execute("""INSERT INTO pam.runs (tenant_id, project, request_id, request_sha256)
                   VALUES (%s,%s,%s,%s) RETURNING run_id""", (*scope, UUID(b["dispatch_id"]), pin))
    run, = cur.fetchone()
    _insert(cur, "INSERT INTO pam.dispatch_bindings (tenant_id,project,run_id,attempt_id,input_commit) VALUES (%s,%s,%s,%s,%s)",
            (*scope, run, attempt, UUID(b["input_commit"])))
    _insert(cur, "INSERT INTO pam.dispatch_import_rows VALUES (%s,%s,%s,%s,%s::bigint[])",
            (*scope, run, binding, [seq for seq, _, _ in rec.events]))
    for _, state, recorded in rec.events:
        record = {"reserved": rec.reservation, "released": rec.delivery}.get(state)
        execution = rec.execution if state == "completed" else None
        _insert(cur, """INSERT INTO pam.dispatch_events
                        (tenant_id, run_id, state, record_id, execution, recorded_at)
                        VALUES (%s,%s,%s,%s,%s,%s)""", (scope[0], run, state, record, execution, recorded))

    if rec.delivery is not None:
        # Restore the final status directly. No new lease, execution or queue
        # transition for a spent claim. The original claim had no expiry.
        status = "in_flight" if rec.claimed else "queued"
        receipt = None
        if rec.execution is not None:
            status = "confirmed"
            receipt = hashlib.sha256(rec.execution.encode()).hexdigest()
        payload = hashlib.sha256((binding + str(rec.reservation)).encode()).hexdigest()
        _insert(cur, """INSERT INTO pam.outbox
                        (tenant_id, run_id, delivery_id, call_id, request_sha256,
                         state, fence, holder, expires_at, receipt_sha256)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (scope[0], run, rec.delivery, attempt, payload, status, int(rec.claimed),
                 attempt if rec.claimed else None, rec.events[3][2] if rec.claimed else None, receipt))


def _prepare(cur, tenant, project):
    cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    cur.execute("SET LOCAL search_path=pg_catalog,pg_temp")
    cur.execute("SET LOCAL synchronous_commit=on")
    cur.execute("""SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=session_user AND current_user=session_user
                   AND NOT (rolsuper OR rolbypassrls OR rolinherit OR rolcreaterole)
                   AND pg_has_role('pam_migrator','MEMBER') AND NOT pg_has_role('pam_runtime','MEMBER')
                   AND current_database()='pam_manager' AND current_setting('fsync')='on'
                   AND current_setting('synchronous_commit')='on'""")
    _require(cur.fetchone() == (1,))
    cur.execute("SET LOCAL ROLE pam_migrator")
    cur.execute("SELECT pg_try_advisory_xact_lock(74105, 6)")
    _require(cur.fetchone() == (True,))
    # Fail on busy writers. Recheck the empty target after obtaining the
    # locks, with a fresh snapshot. Unrelated tenant data is never rewritten.
    cur.execute("""LOCK TABLE pam.tenants, pam.dispatch_ledgers, pam.runs
                   IN SHARE ROW EXCLUSIVE MODE NOWAIT""")
    cur.execute("""SELECT 1 FROM pam.tenants t JOIN pg_catalog.pg_roles r ON r.oid=t.login_oid
                   WHERE t.tenant_id=%s AND pg_has_role(r.oid, 'pam_runtime','MEMBER')
                   AND NOT pg_has_role(r.oid, 'pam_migrator','MEMBER')
                   AND NOT (r.rolsuper OR r.rolbypassrls) AND r.rolcanlogin
                   AND (SELECT array_agg(version::text || ':' || name ORDER BY version)
                        FROM pam.migrations) = ARRAY['1:manager','2:delivery']
                   AND NOT EXISTS (SELECT FROM pam.dispatch_ledgers WHERE tenant_id=t.tenant_id AND project=%s)
                   AND NOT EXISTS (SELECT FROM pam.runs WHERE tenant_id=t.tenant_id AND project=%s)""",
                (tenant, project, project))
    _require(cur.fetchone() == (1,))


def migrate_dispatch(source, *, sha256, ledger_id, tenant, project, connect):
    """Import one private snapshot. The factory supplies an idle migration-only login."""
    try:
        ledger = _uuid(ledger_id)
        _require(type(sha256) is str and re.fullmatch("[0-9a-f]{64}", sha256))
        with _cold_copy(source, sha256) as (raw, check):
            generation, rows = _records(raw, ledger_id, tenant, project)
            events = sum(len(r.events) for r in rows)
            check()
            with closing(connect()) as db:
                _require(db.autocommit is False and db.info.transaction_status == 0)
                try:
                    with db.cursor() as cur:
                        _prepare(cur, tenant, project)
                        _insert(cur, "INSERT INTO pam.dispatch_ledgers (tenant_id,project,ledger_id,generation) VALUES (%s,%s,%s,%s)",
                                (tenant, project, ledger, generation + 1))
                        _insert(cur, """INSERT INTO pam.dispatch_imports
                                        (tenant_id, project, ledger_id, source_sha256,
                                         source_generation, dispatch_count, event_count)
                                        VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                                (tenant, project, ledger, sha256, generation, len(rows), events))
                        for record in rows:
                            _restore(cur, record)
                        check()
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        return dict(dispatches=len(rows), events=events, held=sum(
            r.claimed and r.execution is None for r in rows))
    except DispatchImportError:
        raise
    except Exception:
        raise DispatchImportError("Import unconfirmed. Inspect source and destination before proceeding.") from None
