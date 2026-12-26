"""Trusted-manager adapter for the separate B06 database, schema version 2.

The host supplies a fresh psycopg 3 connection per transaction. No DSN,
credentials, network target or model arguments are interpreted here.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from psycopg import Connection


class StoreError(RuntimeError):
    """Fixed codes only. An unavailable commit may already be durable."""


def _require(condition, code="invalid"):
    if not condition:
        raise StoreError(code)


def _digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value)


@dataclass(frozen=True)
class Delivery:
    run_id: UUID
    delivery_id: UUID
    request_id: UUID
    call_id: UUID
    request_sha256: str
    payload_sha256: str
    state: str
    fence: int
    receipt_sha256: str | None


_STARTUP = """SELECT pam.startup(%s::integer) FROM pg_catalog.pg_roles
              WHERE rolname = session_user AND current_user = session_user
              AND NOT (rolsuper OR rolbypassrls)
              AND pg_has_role('pam_runtime','MEMBER')
              AND NOT pg_has_role('pam_migrator','MEMBER')"""

_SELECT = """SELECT o.run_id, o.delivery_id, r.request_id, o.call_id,
                    r.request_sha256, o.request_sha256, o.state, o.fence, o.receipt_sha256
             FROM pam.outbox o JOIN pam.runs r USING (tenant_id,run_id)
             WHERE o.tenant_id=%s::text AND r.project=%s::text"""

_SEARCH = _SELECT + """
    AND ((%s::text='pending' AND (o.state='queued' OR
                                 (o.state='leased' AND o.expires_at<=statement_timestamp())))
         OR (%s::text='held' AND o.state IN ('in_flight','unknown')))
    AND (%s::uuid IS NULL OR o.delivery_id>%s::uuid)
    ORDER BY o.delivery_id LIMIT %s::integer"""


@dataclass(frozen=True)
class PostgresStore:
    """Bind a manager instance to one tenant, one project and one login factory."""

    tenant: str
    project: str
    connect: Callable[[], Connection] = field(repr=False)

    def __post_init__(self):
        _require(callable(self.connect) and all(type(s) is str and re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", s)
                                               for s in (self.tenant, self.project)))
        with self._transaction():
            pass

    @contextmanager
    def _transaction(self):
        try:
            with closing(self.connect()) as db:
                _require(db.autocommit is False and db.info.transaction_status == 0, "unsafe_session")
                try:
                    with db.cursor() as cur:
                        # Pin the login mapping for the entire transaction, even if
                        # the operator changes it between two stored function calls.
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        cur.execute("SET LOCAL search_path=pg_catalog,pg_temp")
                        # Acknowledging begin_attempt before WAL flush would let
                        # a database crash turn a spent delivery back into work.
                        cur.execute("SET LOCAL synchronous_commit=on")
                        cur.execute("SELECT current_setting('fsync'), current_setting('synchronous_commit')")
                        _require(cur.fetchone() == ("on", "on"), "unsafe_session")
                        cur.execute(_STARTUP, (2,))
                        _require(cur.fetchone() == (self.tenant,), "denied")
                        yield cur
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except StoreError:
            raise
        except Exception as error:
            state = getattr(error, "sqlstate", None)
            if state in ("P0002", "40001", "40P01"):
                raise StoreError("conflict") from None
            if state in ("55000", "42501", "42883"):
                raise StoreError("refused") from None
            raise StoreError("unavailable") from None

    def _delivery(self, cur, delivery_id):
        cur.execute(_SELECT + " AND o.delivery_id=%s::uuid", (self.tenant, self.project, delivery_id))
        row = cur.fetchone()
        _require(row, "denied")
        return Delivery(*row)

    def enqueue(self, request_id: UUID, request_sha256: str, call_id: UUID,
                payload_sha256: str) -> Delivery:
        """Open or recover the run and its logical delivery in one commit."""
        _require(type(request_id) is UUID and type(call_id) is UUID
                 and _digest(request_sha256) and _digest(payload_sha256))
        with self._transaction() as cur:
            cur.execute("SELECT pam.open_run(%s::uuid,%s::text,%s::pam.sha256)",
                        (request_id, self.project, request_sha256))
            run_id, = cur.fetchone()
            cur.execute("SELECT pam.enqueue(%s::uuid,%s::uuid,%s::pam.sha256)",
                        (run_id, call_id, payload_sha256))
            delivery_id, = cur.fetchone()
            return self._delivery(cur, delivery_id)

    def enqueue_existing(self, run_id: UUID, request_id: UUID, request_sha256: str,
                         call_id: UUID, payload_sha256: str) -> Delivery:
        """Only a matching pre-upload intent can create this outbox row."""
        _require(type(run_id) is UUID and type(request_id) is UUID and type(call_id) is UUID
                 and _digest(request_sha256) and _digest(payload_sha256))
        with self._transaction() as cur:
            # Never call open_run here. A reconnected server may have lost
            # the original binding, even if an earlier inspection succeeded.
            cur.execute("""SELECT pam.enqueue(run_id,%s::uuid,%s::pam.sha256)
                           FROM pam.runs WHERE tenant_id=%s::text AND project=%s::text
                           AND run_id=%s::uuid AND request_id=%s::uuid AND request_sha256=%s::pam.sha256""",
                        (call_id, payload_sha256, self.tenant, self.project, run_id, request_id, request_sha256))
            row = cur.fetchone()
            _require(row, "denied")
            item = self._delivery(cur, row[0])
            _require((item.run_id, item.request_id, item.request_sha256, item.call_id, item.payload_sha256)
                     == (run_id, request_id, request_sha256, call_id, payload_sha256), "conflict")
            return item

    def inspect(self, delivery_id: UUID) -> Delivery:
        _require(type(delivery_id) is UUID)
        with self._transaction() as cur:
            return self._delivery(cur, delivery_id)

    def search(self, kind: str, *, after: UUID | None = None, limit: int = 100) -> list[Delivery]:
        """Page through currently eligible or reconciliation-only records."""
        _require(kind in ("pending", "held") and (after is None or type(after) is UUID)
                 and type(limit) is int and 1 <= limit <= 100)
        with self._transaction() as cur:
            cur.execute(_SEARCH, (self.tenant, self.project, kind, kind, after, after, limit))
            return [Delivery(*row) for row in cur.fetchall()]

    def dispatch(self, delivery_id: UUID, worker: UUID,
                 attempt: Callable[[Delivery], str | None], *, seconds: int = 60) -> Delivery:
        """Reserve, durably mark in flight, attempt once, then store a verified pin.

        An exception, absent result or malformed pin means unknown. A crash
        or failed final commit leaves a record to inspect, never auto-replay.
        """
        _require(type(delivery_id) is UUID and type(worker) is UUID and callable(attempt)
                 and type(seconds) is int and 1 <= seconds <= 300)
        with self._transaction() as cur:
            self._delivery(cur, delivery_id)
            cur.execute("SELECT pam.lease(%s::uuid,%s::uuid,%s::integer)", (delivery_id, worker, seconds))
            fence, = cur.fetchone()
        lease = (delivery_id, worker, fence)
        with self._transaction() as cur:
            cur.execute("SELECT pam.begin_attempt(%s::uuid,%s::uuid,%s::bigint)", lease)
            item = self._delivery(cur, delivery_id)
            _require(item.state == "in_flight" and item.fence == fence, "refused")

        # Never hold a transaction across the effect. No retry, even on timeout.
        try:
            receipt = attempt(item)
        except Exception:
            receipt = None
        with self._transaction() as cur:
            cur.execute("SELECT pam.finish_attempt(%s::uuid,%s::uuid,%s::bigint,%s::pam.sha256)",
                        (*lease, receipt if _digest(receipt) else None))
            return self._delivery(cur, delivery_id)
