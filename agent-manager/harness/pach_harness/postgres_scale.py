"""Host-only CHG-1842 simulation on one PostgreSQL manager ledger.

The host supplies trusted identities, a pinned verifier and an in-memory test
route. No target, network transport or rollout switch is provided.
"""
from dataclasses import dataclass
from uuid import UUID, uuid4

from .grants import Principal, Scale, _exact
from .postgres_store import Delivery, StoreError, _digest, _require
from .postgres_suspension import PostgresSuspension, _uuid
from .scale_approval import ScaleVerifier, parse_approval
from .stage_gateway import SimulatedRoute, _check_route, _send_scale


class ReconciliationRequired(StoreError):
    """Inspect this original delivery before any further decision."""

    def __init__(self, delivery_id: UUID):
        super().__init__("reconciliation_required")
        self.delivery_id = delivery_id


@dataclass(frozen=True)
class PostgresScale:
    """Verify signed bytes before admission and again at dispatch."""

    tree: PostgresSuspension
    verifier: ScaleVerifier

    def __post_init__(self):
        _require(isinstance(self.tree, PostgresSuspension) and self.tree.store.tenant == "shop"
                 and type(self.verifier) is ScaleVerifier, "denied")

    def _proof(self, manager, raw, signature):
        self.tree._manager(manager)
        approval = parse_approval(raw)
        _require(approval.project == self.tree.store.project and approval.tenant == "shop"
                 and approval.issuer == "fixture", "denied")
        digest = self.verifier.verify(approval, signature, Scale())
        _require(_digest(digest), "refused")
        return approval, digest

    def _match(self, cur, delivery_id, approval, digest):
        # A generic outbox delivery with the same digest grants no action.
        item = self.tree.store._delivery(cur, delivery_id)
        _require(item.delivery_id == delivery_id and item.run_id == UUID(approval.run_id)
                 and item.call_id == UUID(approval.call_id) and item.payload_sha256 == digest, "denied")
        cur.execute("""SELECT approval_id, epoch_id, expires_unix, request_sha256
                       FROM pam.scale_binding(%s::uuid)""", (delivery_id,))
        _require(cur.fetchall() == [(UUID(approval.approval_id), UUID(approval.epoch_id),
                                     approval.expires, digest)], "denied")
        return item

    def authorize(self, manager, raw: bytes, signature: bytes) -> Delivery:
        approval, digest = self._proof(manager, raw, signature)
        run = UUID(approval.run_id)
        with self.tree.store._transaction() as cur:
            request = self.tree._bound(cur, run)
            cur.execute("""SELECT pam.scale_authorize(%s::uuid,%s::uuid,%s::pam.sha256,
                                                       %s::uuid,%s::uuid,%s::bigint)""",
                        (run, UUID(approval.call_id), digest, UUID(approval.approval_id),
                         UUID(approval.epoch_id), approval.expires))
            row = cur.fetchone()
            _require(row and len(row) == 1 and _uuid(row[0]), "refused")
            item = self._match(cur, row[0], approval, digest)
            _require(request == (item.request_id, item.request_sha256)
                     and item.state in ("queued", "leased", "in_flight", "unknown", "confirmed"), "conflict")
            return item

    def simulate(self, manager, writer: Principal, delivery_id: UUID, raw: bytes, signature: bytes,
                 submitted: Scale, *, route: SimulatedRoute) -> Delivery:
        """Attempt a conditional patch once. The callback can never confirm a write."""
        _check_route(route)
        _require(_uuid(delivery_id))
        approval, digest = self._proof(manager, raw, signature)
        _require(type(writer) is Principal
                 and all(type(x) is str for x in (writer.tenant, writer.issuer, writer.subject))
                 and writer == Principal("shop", "fixture", approval.writer),
                 "denied")
        rejected = not _exact(submitted)
        with self.tree.store._transaction() as cur:
            item = self._match(cur, delivery_id, approval, digest)
            if item.state in ("in_flight", "unknown"):
                raise ReconciliationRequired(delivery_id)
            _require(item.state in ("queued", "leased"), "conflict")
            if rejected:
                cur.execute("SELECT pam.scale_reject(%s::uuid,%s::pam.sha256)", (delivery_id, digest))
                _require(self.tree.store._delivery(cur, delivery_id).state == "revoked", "refused")
        # Commit rejection before surfacing it so a correction needs a fresh approval.
        if rejected:
            raise StoreError("denied")

        begun = False

        def attempt(started):
            nonlocal begun
            begun = True
            # PostgresStore calls this only after begin_attempt commits.
            # A lost reply or failed final check preserves uncertainty.
            _require(started.delivery_id == delivery_id and started.run_id == item.run_id
                     and started.call_id == item.call_id and started.payload_sha256 == digest, "refused")
            status = self.tree.status(manager, item.run_id)
            _require(not status.blocked and status.epoch_id == UUID(approval.epoch_id), "denied")
            _require(self.verifier.verify(approval, signature, submitted) == digest, "denied")
            _check_route(route)
            _send_scale(route, delivery_id.hex, Scale())
            # Independent evidence is required even for a 200 response.
            return None

        try:
            result = self.tree.store.dispatch(delivery_id, uuid4(), attempt)
            _require(result.delivery_id == delivery_id and result.state == "unknown"
                     and result.receipt_sha256 is None, "unavailable")
            return result
        except StoreError as error:
            # A lost commit reply can hide a durable begin. A refused finish
            # can follow an actual send. Never invite a replacement attempt.
            if begun or str(error) == "unavailable":
                raise ReconciliationRequired(delivery_id) from None
            raise
