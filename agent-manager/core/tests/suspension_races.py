"""B24 transactions on the disposable manager-db sidecar. No external effects."""
from concurrent.futures import Future, ThreadPoolExecutor
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg

from pach_harness.postgres_store import PostgresStore, StoreError


_OPEN = "SELECT pam.tree_open(%s::uuid,%s::text,%s::pam.sha256,%s::uuid)"
_STATUS = "SELECT epoch_id,hold_id,blocked FROM pam.tree_status(%s::uuid)"
_GRANT = "SELECT pam.tree_authorize(%s::uuid,%s::uuid,%s::pam.sha256,%s::uuid,%s::uuid)"
_PAUSE = "SELECT run_id,delivery_id,state FROM pam.tree_pause(%s::uuid,%s::boolean,%s::uuid)"
_LEASE = "SELECT pam.lease(%s::uuid,%s::uuid,120)"
_BEGIN = "SELECT pam.begin_attempt(%s::uuid,%s::uuid,%s::bigint)"
_FINISH = "SELECT pam.finish_attempt(%s::uuid,%s::uuid,%s::bigint,%s::pam.sha256)"
_HISTORY = """SELECT state,fence,holder,expires_at,receipt_sha256
              FROM pam.events WHERE delivery_id=%s::uuid ORDER BY seq"""
_RECEIPT = "c" * 64


def _check(ok, step):
    if not ok:
        raise StoreError(step)


def _query(cur, sql, *args):
    # Distinguish a real serialization failure from a deadlock, missing row
    # or lock timeout before the adapter groups several codes as 'conflict'.
    try:
        return cur.execute(sql, args).fetchall()
    except psycopg.Error as error:
        raise StoreError(error.sqlstate or "database error") from None


def _call(store, sql, *args):
    with store._transaction() as cur:
        cur.execute("SET LOCAL statement_timeout='12s'")
        return _query(cur, sql, *args)


def _refused(code, fn, *args):
    try:
        fn(*args)
    except StoreError as error:
        if str(error) != code:
            raise
    else:
        raise StoreError("unexpected suspension grant")


def _race(store, peer, first, second, *, nowait=False):
    """Hold the winner until the other backend blocks or rejects NOWAIT."""
    ready = Future()

    def compete():
        with peer._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='12s'")
            ready.set_result(cur.connection.info.backend_pid)
            return _query(cur, *second)

    # The pool must outlive the transaction so a failed barrier releases
    # the blocking locks before waiting for the second connection to close.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='12s'")
            result = _query(cur, *first)
            contender = pool.submit(compete)
            pid = ready.result(timeout=6)
            owner = cur.connection.info.backend_pid
            _check(pid != owner, "shared backend")
            if nowait:
                # The sibling holds its own outbox row. Its inverted request
                # for the locked tree root must fail before the winner commits.
                _refused("40001", contender.result, 5)
                return result
            deadline = monotonic() + 5
            while owner not in _query(cur, "SELECT pg_blocking_pids(%s::integer)", pid)[0][0]:
                _check(not contender.done() and monotonic() < deadline, "missing transaction barrier")
                sleep(0.01)
        _refused("40001", contender.result, 12)
    return result


def run(connect, store):
    """Use the same restricted tenant login for independent RR transactions."""
    peer = PostgresStore("alpha", store.project, lambda: connect("tenant_a"))

    def scalar(sql, *args):
        return _call(store, sql, *args)[0][0]

    def open_run(parent=None):
        return scalar(_OPEN, uuid4(), store.project, "a" * 64, parent)

    def status(run_id):
        rows = _call(peer, _STATUS, run_id)
        _check(len(rows) == 1, "missing tree status")
        epoch, hold, blocked = rows[0]
        _check(isinstance(epoch, UUID) and (hold is None or isinstance(hold, UUID))
               and type(blocked) is bool, "invalid tree status")
        return epoch, hold, blocked

    def grant(run_id):
        # Capture the epoch when approval is issued, never at admission retry.
        return run_id, uuid4(), "b" * 64, uuid4(), status(run_id)[0]

    def lease(delivery):
        worker = uuid4()
        return delivery, worker, scalar(_LEASE, delivery, worker)

    def history(delivery):
        return _call(peer, _HISTORY, delivery)

    root = open_run()
    branch = open_run(root)
    leaf = open_run(branch)
    sibling = open_run(root)
    queued_grant, leased_grant = grant(branch), grant(leaf)
    queued = scalar(_GRANT, *queued_grant)
    leased = scalar(_GRANT, *leased_grant)
    token = lease(leased)
    outside = scalar(_GRANT, *grant(sibling))
    delayed = grant(leaf)
    sibling_approval = grant(sibling)
    sibling_status = status(sibling)
    original = status(branch), status(leaf)

    # Force a statement failure after the entire subtree has been updated.
    # Another connection must see neither tentative changes nor orphan events.
    def snapshot():
        return [(peer.inspect(key), history(key)) for key in (queued, leased, outside)]

    before = snapshot()

    def rollback():
        with store._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='12s'")
            _check(_query(cur, _PAUSE, branch, True, None) == [], "rollback pause report")
            for key in (queued, leased):
                _check(_query(cur, _HISTORY, key)[-1][0] == "revoked", "missing tentative revocation")
            _check(snapshot() == before, "dirty suspension read")
            _query(cur, _BEGIN, *token)

    _refused("55000", rollback)
    _check(snapshot() == before and (status(branch), status(leaf)) == original,
           "partial suspension rollback")
    _check(scalar(_GRANT, *queued_grant) == queued and scalar(_GRANT, *leased_grant) == leased,
           "lost authorization on rollback")

    # Pause wins. A worker holding a valid pre-pause fence cannot commit.
    rows = _race(store, peer, (_PAUSE, branch, True, None), (_BEGIN, *token))
    _check(rows == [], "unused delivery reported as attempted")
    paused = status(branch), status(leaf)
    first_hold = paused[0][1]
    _check(first_hold is not None and paused[0][2] and paused[1][1:] == (None, True),
           "incorrect local or inherited hold")
    _check(all(new[0] != old[0] for new, old in zip(paused, original)), "pause retained approval epoch")
    for item, events in before[:2]:
        key = item.delivery_id
        revoked = peer.inspect(key)
        _check((revoked.state, revoked.fence) == ("revoked", item.fence + 1), "invalid revocation")
        _check(history(key) == events + [("revoked", revoked.fence, None, None, None)], "revocation event")
        _refused("P0002", _call, peer, _LEASE, key, uuid4())
    _refused("55000", _call, peer, _BEGIN, *token)
    _refused("P0002", _call, peer, _GRANT, *grant(leaf))
    _race(store, peer, (_PAUSE, branch, True, None), (_LEASE, outside, uuid4()), nowait=True)
    _check((status(branch), status(leaf)) == paused, "pause retry changed hold or epoch")
    _check((peer.inspect(outside), history(outside)) == before[2] and status(sibling) == sibling_status,
           "sibling changed")
    completed = peer.dispatch(outside, uuid4(), lambda item: _RECEIPT)
    _check(completed.state == "confirmed" and completed.receipt_sha256 == _RECEIPT, "sibling stalled")

    _refused("P0002", _call, peer, _PAUSE, branch, True, first_hold)
    _refused("P0002", _call, peer, _PAUSE, branch, False, None)
    _check(_call(store, _PAUSE, branch, False, first_hold) == [], "resume report")
    _refused("P0002", _call, peer, _PAUSE, branch, False, first_hold)
    resumed = status(branch), status(leaf)
    for active_status, held, prior in zip(resumed, paused, original):
        _check(active_status[1:] == (None, False) and active_status[0] not in (held[0], prior[0]),
               "resume restored stale approval epoch")
    _refused("55000", _call, peer, _BEGIN, *token)
    # These IDs have never reached admission. Only the approval epoch is stale.
    _refused("P0002", _call, peer, _GRANT, *delayed)
    _refused("P0002", _call, peer, _GRANT, *delayed[:-1], None)
    for run_id, call, pin, approval, _ in (queued_grant, leased_grant):
        current = status(run_id)[0]
        for key, auth in ((call, approval), (uuid4(), approval), (call, uuid4())):
            _refused("P0002", _call, peer, _GRANT, run_id, key, pin, auth, current)

    # Worker wins on a fresh approval. The old pause snapshot must abort.
    # The retry reports both the live attempt and an earlier unknown outcome.
    unknown = scalar(_GRANT, *grant(branch))
    _check(peer.dispatch(unknown, uuid4(), lambda item: None).state == "unknown", "unknown outcome")
    active = scalar(_GRANT, *grant(leaf))
    fresh = lease(active)
    pending = scalar(_GRANT, *grant(branch))
    unpaused = (peer.inspect(pending), history(pending))
    _race(peer, store, (_BEGIN, *fresh), (_PAUSE, branch, True, None))
    _check(store.inspect(active).state == "in_flight", "lost committed attempt")
    _check((peer.inspect(pending), history(pending)) == unpaused and (status(branch), status(leaf)) == resumed,
           "partial conflicting pause")
    expected = {(leaf, active, "in_flight"), (branch, unknown, "unknown")}
    for _ in range(2):
        held = _call(store, _PAUSE, branch, True, None)
        _check(len(held) == 2 and set(held) == expected, "incomplete suspension report")
    _check(store.inspect(pending).state == "revoked", "missing retry revocation")
    # A delayed retry of the first resume must leave this later hold intact.
    later = status(branch)
    second_hold = later[1]
    _check(second_hold not in (None, first_hold) and later[2], "hold identifier reused")
    _refused("P0002", _call, peer, _PAUSE, branch, False, first_hold)
    _check(status(branch) == later and status(leaf)[2], "stale resume cleared newer hold")
    _call(peer, _FINISH, *fresh, _RECEIPT)
    _check(store.inspect(active).receipt_sha256 == _RECEIPT, "missing in-flight completion")
    _check(_call(store, _PAUSE, branch, False, second_hold) == [(branch, unknown, "unknown")],
           "unknown lost on resume")
    _check(status(sibling) == sibling_status, "unrelated hold invalidated sibling approval")
    retained = scalar(_GRANT, *sibling_approval)
    _check(peer.dispatch(retained, uuid4(), lambda item: _RECEIPT).state == "confirmed",
           "unchanged sibling approval refused")
    for key in (queued, leased, active, unknown, pending):
        _refused("P0002", _call, peer, _LEASE, key, uuid4())
    print("manager suspension races verified")
