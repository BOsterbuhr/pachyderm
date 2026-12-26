"""Host-only subtree controls for the optional B24 manager database extension.

The manager supplies a previously verified, single-use approval reference.
This boundary does not validate an external change ticket or contact a target.
"""
from dataclasses import dataclass
from uuid import UUID

from .postgres_store import Delivery, PostgresStore, _digest, _require
from .run_control import _auth


@dataclass(frozen=True, slots=True)
class Outstanding:
    run_id: UUID
    delivery_id: UUID
    state: str


def _uuid(value):
    return type(value) is UUID and value.int != 0


@dataclass(frozen=True)
class PostgresSuspension:
    """Use one host-configured project and the existing fenced delivery protocol."""

    store: PostgresStore

    def __post_init__(self):
        _require(isinstance(self.store, PostgresStore))

    def _manager(self, principal):
        _require(_auth(principal) == (self.store.tenant, self.store.project), "denied")

    def _bound(self, cur, run_id):
        # Check the host's project in the same snapshot as the operation.
        # The login determines the tenant. Neither comes from worker arguments.
        cur.execute("""SELECT request_id,request_sha256 FROM pam.runs
                       WHERE tenant_id=%s::text AND project=%s::text AND run_id=%s::uuid""",
                    (self.store.tenant, self.store.project, run_id))
        row = cur.fetchone()
        _require(row and len(row) == 2 and _uuid(row[0]) and _digest(row[1]), "denied")
        return row

    def open(self, principal, request_id: UUID, request_sha256: str, *, parent: UUID | None = None) -> UUID:
        """Create a root or link a fresh child permanently to its parent."""
        self._manager(principal)
        _require(_uuid(request_id) and _digest(request_sha256) and (parent is None or _uuid(parent)))
        with self.store._transaction() as cur:
            if parent is not None:
                self._bound(cur, parent)
            cur.execute("SELECT pam.tree_open(%s::uuid,%s::text,%s::pam.sha256,%s::uuid)",
                        (request_id, self.store.project, request_sha256, parent))
            row = cur.fetchone()
            _require(row and len(row) == 1 and _uuid(row[0]), "refused")
            _require(self._bound(cur, row[0]) == (request_id, request_sha256), "conflict")
            return row[0]

    def authorize(self, principal, run_id: UUID, call_id: UUID, payload_sha256: str,
                  approval_id: UUID) -> Delivery:
        """Record the verified reference and enqueue only its bound request."""
        self._manager(principal)
        _require(all(_uuid(v) for v in (run_id, call_id, approval_id)) and _digest(payload_sha256))
        with self.store._transaction() as cur:
            request_id, digest = self._bound(cur, run_id)
            cur.execute("SELECT pam.tree_authorize(%s::uuid,%s::uuid,%s::pam.sha256,%s::uuid)",
                        (run_id, call_id, payload_sha256, approval_id))
            row = cur.fetchone()
            _require(row and len(row) == 1 and _uuid(row[0]), "refused")
            item = self.store._delivery(cur, row[0])
            _require((item.run_id, item.delivery_id, item.request_id, item.call_id,
                      item.request_sha256, item.payload_sha256)
                     == (run_id, row[0], request_id, call_id, digest, payload_sha256)
                     and item.state in ("queued", "leased", "in_flight", "unknown", "confirmed"), "conflict")
            return item

    def _pause(self, principal, run_id: UUID, paused: bool) -> tuple[Outstanding, ...]:
        self._manager(principal)
        _require(_uuid(run_id))
        with self.store._transaction() as cur:
            self._bound(cur, run_id)
            # Keep unmatched rows so a bad scope or state aborts the transition
            # instead of silently presenting an incomplete reconciliation list.
            cur.execute("""SELECT p.run_id, p.delivery_id, p.state, r.project, o.state
                           FROM pam.tree_pause(%s::uuid,%s::boolean) AS p
                           LEFT JOIN pam.outbox o ON o.tenant_id=%s::text AND o.run_id=p.run_id
                               AND o.delivery_id=p.delivery_id
                           LEFT JOIN pam.runs r ON r.tenant_id=o.tenant_id AND r.run_id=o.run_id
                           ORDER BY p.run_id,p.delivery_id""", (run_id, paused, self.store.tenant))
            seen = set()
            held = []
            for child, delivery, state, project, current in cur.fetchall():
                _require(_uuid(child) and _uuid(delivery) and delivery not in seen
                         and state in ("in_flight", "unknown") and current == state
                         and project == self.store.project, "refused")
                seen.add(delivery)
                held.append(Outstanding(child, delivery, state))
            return tuple(held)

    def suspend(self, principal, run_id: UUID) -> tuple[Outstanding, ...]:
        """Revoke unused work and report unresolved attempts in this subtree."""
        return self._pause(principal, run_id, True)

    def resume(self, principal, run_id: UUID) -> tuple[Outstanding, ...]:
        """Remove only the selected hold. Never restore an old approval."""
        return self._pause(principal, run_id, False)
