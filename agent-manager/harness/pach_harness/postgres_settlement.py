"""Host-only review of a signed CHG-1842 observation on an isolated manager.

The auditor owns the verification keys and a separate database login. Neither
this code nor the observation functions issue grants or contact a target.
"""
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import re
from uuid import UUID

from .postgres_scale import ReconciliationRequired
from .postgres_store import PostgresStore, StoreError, _digest, _require
from .postgres_suspension import _uuid
from .run_control import _auth
from .scale_evidence import verified_scale_evidence


@dataclass(frozen=True, slots=True)
class ScaleOutcome:
    """Audit result at a single snapshot. It says nothing about service health."""

    outcome: str
    response: int | None = None
    ticket_pin: str | None = None
    audit_pin: str | None = None
    event_id: UUID | None = None


def read_outcome(store: PostgresStore, principal, delivery_id: UUID) -> ScaleOutcome:
    """Historical snapshot only. Use review_current for the current evidence check."""
    _require(_uuid(delivery_id) and isinstance(store, PostgresStore))
    _require(store.tenant == "shop" and _auth(principal, read=True) == (store.tenant, store.project), "denied")
    with store._transaction() as cur:
        item = store._delivery(cur, delivery_id)
        _require(item.delivery_id == delivery_id, "denied")
        cur.execute("""SELECT outcome, response, ticket_pin, audit_pin, event_id
                       FROM pam.scale_outcome(%s::uuid)""", (delivery_id,))
        rows = cur.fetchall()
        _require(len(rows) == 1 and len(rows[0]) == 5, "refused")
        row = ScaleOutcome(*rows[0])
        if row.outcome in ("conflict", "unknown"):
            _require(row == ScaleOutcome(row.outcome)
                     and (row.outcome == "unknown" or item.state == "unknown"), "refused")
        else:
            _require(item.state == "unknown" and type(row.response) is int
                     and row.outcome in ("applied", "rejected")
                     and {200: "applied", 409: "rejected", 429: "rejected"}.get(row.response) == row.outcome
                     and _digest(row.ticket_pin) and _digest(row.audit_pin) and _uuid(row.event_id), "refused")
        return row


def review_current(store: PostgresStore, principal, delivery_id: UUID, directory: Path, *,
                   approval: bytes, approval_signature: bytes, approver_key: Path,
                   ticket_key: Path, audit_key: Path, ticket_sha256: str, audit_sha256: str) -> ScaleOutcome:
    """Require a current, independently pinned export for a decisive presentation.

    Authorization precedes file access. Never fall back to the last good record
    after a gap. No observation or delivery is created by this read path.
    """
    prior = read_outcome(store, principal, delivery_id)
    if prior.outcome in ("unknown", "conflict"):
        return prior
    try:
        evidence = verified_scale_evidence(
            directory, approval=approval, approval_signature=approval_signature,
            approver_key=approver_key, ticket_key=ticket_key, audit_key=audit_key,
            ticket_sha256=ticket_sha256, audit_sha256=audit_sha256)
    except ValueError:
        return ScaleOutcome("unknown")
    # Another reviewer can commit a conflicting observation during verification.
    current = read_outcome(store, principal, delivery_id)
    if current.outcome in ("unknown", "conflict"):
        return current
    if (current != prior or evidence.delivery_id != delivery_id or evidence.approval.project != store.project
            or evidence.ticket_pin != current.ticket_pin or evidence.audit_pin != current.audit_pin
            or evidence.event_id != current.event_id or evidence.response != current.response):
        return ScaleOutcome("unknown")
    return current


def _arguments(evidence):
    return (evidence.delivery_id, UUID(evidence.approval.run_id), evidence.approval.project,
            evidence.revision, evidence.digest, evidence.ticket_pin, evidence.audit_pin,
            evidence.event_id, evidence.response, evidence.window_start, evidence.response_time,
            evidence.window_end, UUID(evidence.approval.call_id), UUID(evidence.approval.approval_id),
            UUID(evidence.approval.epoch_id), evidence.approval.issued, evidence.approval.expires)


_OBSERVE = """SELECT pam.scale_observe(%s::uuid,%s::uuid,%s::text,%s::pam.sha256,
                                        %s::pam.sha256,%s::pam.sha256,%s::pam.sha256,%s::uuid,
                                        %s::integer,%s::timestamptz,%s::timestamptz,%s::timestamptz,
                                        %s::uuid,%s::uuid,%s::uuid,%s::bigint,%s::bigint)"""


@dataclass(frozen=True)
class ScaleAuditor:
    """Use only an operator-provided connection factory and independent trust anchors."""

    project: str
    connect: Callable = field(repr=False)
    approver_key: Path = field(repr=False)
    ticket_key: Path = field(repr=False)
    audit_key: Path = field(repr=False)

    def __post_init__(self):
        _require(callable(self.connect) and type(self.project) is str
                 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", self.project))

    def observe(self, delivery_id: UUID, directory: Path, *, approval: bytes,
                approval_signature: bytes, ticket_sha256: str, audit_sha256: str) -> str:
        """Verify offline first. A conflict is a durable hold, never grounds for a retry."""
        _require(_uuid(delivery_id))
        evidence = verified_scale_evidence(
            directory, approval=approval, approval_signature=approval_signature,
            approver_key=self.approver_key, ticket_key=self.ticket_key, audit_key=self.audit_key,
            ticket_sha256=ticket_sha256, audit_sha256=audit_sha256)
        _require(evidence.delivery_id == delivery_id and evidence.approval.project == self.project, "denied")
        expected = {200: "applied", 409: "rejected", 429: "rejected"}[evidence.response]
        try:
            with closing(self.connect()) as db:
                _require(db.autocommit is False and db.info.transaction_status == 0, "unsafe_session")
                try:
                    with db.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        cur.execute("SET LOCAL search_path=pg_catalog,pg_temp")
                        cur.execute("SET LOCAL synchronous_commit=on")
                        cur.execute("SET LOCAL statement_timeout='10s'")
                        cur.execute("""SELECT session_user, current_user, current_database(),
                                              current_setting('fsync'), current_setting('synchronous_commit')""")
                        _require(cur.fetchone() == ("shop_auditor", "shop_auditor", "pam_manager", "on", "on"),
                                 "unsafe_session")
                        cur.execute(_OBSERVE, _arguments(evidence))
                        rows = cur.fetchall()
                        _require(rows in ([(expected,)], [("conflict",)]), "refused")
                    db.commit()
                    return rows[0][0]
                except BaseException:
                    db.rollback()
                    raise
        except StoreError:
            raise
        except Exception as error:
            if getattr(error, "sqlstate", None) in ("42501", "P0002", "55000", "42883"):
                raise StoreError("refused") from None
            # A concurrent observer or lost commit may already have changed
            # the durable outcome. Reread before resubmitting the same evidence.
            raise ReconciliationRequired(delivery_id) from None
