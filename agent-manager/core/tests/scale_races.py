"""Synthetic scale admissions on the isolated manager-db sidecar, before the gateway trial."""
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

from pach_harness.grants import Scale
from pach_harness.native_identity import Principal
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.postgres_suspension import PostgresSuspension
from pach_harness.scale_approval import ScaleApproval, canonical_bytes
from suspension_races import (_BEGIN, _FINISH, _GRANT, _HISTORY, _LEASE, _call,
                              _check, _query, _race, _refused)


_AUTHORIZE = """SELECT pam.scale_authorize(%s::uuid,%s::uuid,%s::pam.sha256,
                                           %s::uuid,%s::uuid,%s::bigint)"""
_BINDING = """SELECT approval_id,epoch_id,expires_unix,request_sha256
              FROM pam.scale_binding(%s::uuid)"""
_REJECT = "SELECT pam.scale_reject(%s::uuid,%s::pam.sha256)"
_NOW = "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint"


def _wait_expired(store, delivery, expires):
    # Test the approval clock independently of the much longer worker lease.
    deadline = monotonic() + 7
    while _call(store, _NOW)[0][0] < expires:
        _check(monotonic() < deadline, "approval expiry timeout")
        sleep(0.1)
    rows = _call(store, """SELECT state,expires_at>clock_timestamp() FROM pam.outbox
                           WHERE delivery_id=%s::uuid""", delivery)
    _check(rows == [("leased", True)], "lease expired before approval check")


def exercise(connect):
    def project(name):
        manager = Principal("controller", "shop", name, "manager", "robot:manager")
        store = PostgresStore(manager.tenant, name, lambda: connect("tenant_shop"))
        tree = PostgresSuspension(store)
        root = tree.open(manager, uuid4(), "a" * 64)
        leaf = tree.open(manager, uuid4(), "b" * 64, parent=root)

        def approval(seconds=120):
            # The SQL fixture uses unique synthetic pins. Signature validation
            # runs separately at the trusted host boundary.
            call, proof = uuid4(), uuid4()
            epoch = tree.status(manager, leaf).epoch_id
            issued = _call(store, _NOW)[0][0]
            envelope = ScaleApproval("shop", "fixture", name, leaf.hex, call.hex, epoch.hex, proof.hex,
                                     "requester", "approver", "writer", issued, issued + seconds, Scale())
            pin = sha256(canonical_bytes(envelope)).hexdigest()
            return leaf, call, pin, proof, epoch, envelope.expires

        def revoke(delivery):
            held = tree.suspend(manager, root)
            _check(not held.outstanding and store.inspect(delivery).state == "revoked",
                   "incomplete scale revocation")
            released = tree.resume(manager, root, held.status.hold_id)
            _check(not released.status.blocked and not released.outstanding, "scale hold not released")
            _refused("P0002", _call, store, _LEASE, delivery, uuid4())

        return store, approval, revoke

    left, first, revoke_left = project("pam-scale-race-a")
    right, second, revoke_right = project("pam-scale-race-b")
    foreign = PostgresStore("alpha", left.project, lambda: connect("tenant_a"))

    def check_binding(store, delivery, grant):
        run, call, pin, proof, epoch, expires = grant
        item = store.inspect(delivery)
        _check((item.run_id, item.call_id, item.payload_sha256) == (run, call, pin), "wrong scale delivery")
        _check(_call(store, _BINDING, delivery) == [(proof, epoch, expires, pin)], "changed scale binding")

    # An ordinary tree grant with the same IDs cannot acquire scale authority.
    generic = first()
    ordinary = _call(left, _GRANT, *generic[:-1])[0][0]
    _refused("P0002", _call, left, _BINDING, ordinary)
    _refused("P0002", _call, left, _AUTHORIZE, *generic)
    revoke_left(ordinary)

    # Roll back an entire tentative history, including the global reservation.
    # No callback runs, and no attempt or receipt is committed.
    winner, contender = first(), second()
    tentative = []

    def rollback():
        with left._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='10s'")
            delivery = _query(cur, _AUTHORIZE, *winner)[0][0]
            tentative.append(delivery)
            worker = uuid4()
            fence = _query(cur, _LEASE, delivery, worker)[0][0]
            _query(cur, _BEGIN, delivery, worker, fence)
            _query(cur, _FINISH, delivery, worker, fence, None)
            _check(_query(cur, _HISTORY, delivery)[-1][0] == "unknown", "missing tentative attempt")
            _check(not _call(right, _HISTORY, delivery), "dirty scale read")
            raise StoreError("test rollback")

    _refused("test rollback", rollback)
    _refused("P0002", _call, left, _BINDING, tentative[0])
    _check(not _call(left, _HISTORY, tentative[0]) and not left.search("pending") and not left.search("held"),
           "partial scale rollback")

    # Wait for the independent second backend to block on the first transaction.
    # Its stale snapshot must abort with 40001. A fresh transaction must still
    # refuse the second project even though its root, call and digest differ.
    rows = _race(left, right, (_AUTHORIZE, *winner), (_AUTHORIZE, *contender))
    delivery = rows[0][0]
    check_binding(left, delivery, winner)
    _refused("P0002", _call, foreign, _BINDING, delivery)
    _refused("P0002", _call, left, _REJECT, delivery, contender[2])
    _check(_call(left, _AUTHORIZE, *winner) == rows, "duplicate scale admission")
    _refused("P0002", _call, left, _AUTHORIZE, *winner[:-1], winner[-1] + 1)
    _refused("P0002", _call, right, _AUTHORIZE, *contender)
    _check([d.delivery_id for d in left.search("pending")] == [delivery] and not right.search("pending"),
           "multiple scale winners")
    revoke_left(delivery)
    check_binding(left, delivery, winner)
    _refused("P0002", _call, left, _AUTHORIZE, *winner)

    # A worker with the right fence but an expired approval must not start.
    short = second(seconds=3)
    aged = _call(right, _AUTHORIZE, *short)[0][0]
    worker = uuid4()
    fence = _call(right, _LEASE, aged, worker)[0][0]
    _wait_expired(right, aged, short[-1])
    _refused("P0002", _call, right, _BEGIN, aged, worker, fence)
    _check([row[0] for row in _call(right, _HISTORY, aged)] == ["queued", "leased"],
           "expired approval reached begin")
    check_binding(right, aged, short)
    _refused("P0002", _call, left, _AUTHORIZE, *first())
    revoke_right(aged)
    check_binding(right, aged, short)

    # Only a fresh admission can use the slot again. Leave it free for the
    # sidecar's subsequent gateway trial, with every committed delivery revoked.
    fresh = first()
    last = _call(left, _AUTHORIZE, *fresh)[0][0]
    check_binding(left, last, fresh)
    _call(left, _REJECT, last, fresh[2])
    _check(left.inspect(last).state == "revoked", "scale rejection failed")
    check_binding(left, last, fresh)
    for store in (left, right):
        _check(not store.search("pending") and not store.search("held"), "scale work left behind")
    print("manager scale admission races verified")
