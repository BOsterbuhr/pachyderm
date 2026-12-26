"""B24 transactions on the disposable manager-db sidecar. No external effects."""
from concurrent.futures import Future, ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import psycopg

from pach_harness.postgres_store import PostgresStore, StoreError


_OPEN = "SELECT pam.tree_open(%s::uuid,%s::text,%s::pam.sha256,%s::uuid)"
_GRANT = "SELECT pam.tree_authorize(%s::uuid,%s::uuid,%s::pam.sha256,%s::uuid)"
_PAUSE = "SELECT run_id,delivery_id,state FROM pam.tree_pause(%s::uuid,%s::boolean)"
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

    def grant(run_id):
        return run_id, uuid4(), "b" * 64, uuid4()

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

    # Force a statement failure after the entire subtree has been updated.
    # Another connection must see neither tentative changes nor orphan events.
    def snapshot():
        return [(peer.inspect(key), history(key)) for key in (queued, leased, outside)]

    before = snapshot()

    def rollback():
        with store._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='12s'")
            _check(_query(cur, _PAUSE, branch, True) == [], "rollback pause report")
            for key in (queued, leased):
                _check(_query(cur, _HISTORY, key)[-1][0] == "revoked", "missing tentative revocation")
            _check(snapshot() == before, "dirty suspension read")
            _query(cur, _BEGIN, *token)

    _refused("55000", rollback)
    _check(snapshot() == before, "partial suspension rollback")
    _check(scalar(_GRANT, *queued_grant) == queued and scalar(_GRANT, *leased_grant) == leased,
           "lost authorization on rollback")

    # Pause wins. A worker holding a valid pre-pause fence cannot commit.
    rows = _race(store, peer, (_PAUSE, branch, True), (_BEGIN, *token))
    _check(rows == [], "unused delivery reported as attempted")
    for item, events in before[:2]:
        key = item.delivery_id
        revoked = peer.inspect(key)
        _check((revoked.state, revoked.fence) == ("revoked", item.fence + 1), "invalid revocation")
        _check(history(key) == events + [("revoked", revoked.fence, None, None, None)], "revocation event")
        _refused("P0002", _call, peer, _LEASE, key, uuid4())
    _refused("55000", _call, peer, _BEGIN, *token)
    _refused("P0002", _call, peer, _GRANT, *grant(leaf))
    _race(store, peer, (_PAUSE, branch, True), (_LEASE, outside, uuid4()), nowait=True)
    _check((peer.inspect(outside), history(outside)) == before[2], "sibling changed")
    completed = peer.dispatch(outside, uuid4(), lambda item: _RECEIPT)
    _check(completed.state == "confirmed" and completed.receipt_sha256 == _RECEIPT, "sibling stalled")

    _check(_call(store, _PAUSE, branch, False) == [], "resume report")
    _refused("55000", _call, peer, _BEGIN, *token)
    for run_id, call, pin, approval in (queued_grant, leased_grant):
        for key, auth in ((call, approval), (uuid4(), approval), (call, uuid4())):
            _refused("P0002", _call, peer, _GRANT, run_id, key, pin, auth)

    # Worker wins on a fresh approval. The old pause snapshot must abort.
    # The retry reports both the live attempt and an earlier unknown outcome.
    unknown = scalar(_GRANT, *grant(branch))
    _check(peer.dispatch(unknown, uuid4(), lambda item: None).state == "unknown", "unknown outcome")
    active = scalar(_GRANT, *grant(leaf))
    fresh = lease(active)
    pending = scalar(_GRANT, *grant(branch))
    unpaused = (peer.inspect(pending), history(pending))
    _race(peer, store, (_BEGIN, *fresh), (_PAUSE, branch, True))
    _check(store.inspect(active).state == "in_flight", "lost committed attempt")
    _check((peer.inspect(pending), history(pending)) == unpaused, "partial conflicting pause")
    expected = {(leaf, active, "in_flight"), (branch, unknown, "unknown")}
    for _ in range(2):
        held = _call(store, _PAUSE, branch, True)
        _check(len(held) == 2 and set(held) == expected, "incomplete suspension report")
    _check(store.inspect(pending).state == "revoked", "missing retry revocation")
    _call(peer, _FINISH, *fresh, _RECEIPT)
    _check(store.inspect(active).receipt_sha256 == _RECEIPT, "missing in-flight completion")
    _check(_call(store, _PAUSE, branch, False) == [(branch, unknown, "unknown")], "unknown lost on resume")
    for key in (queued, leased, active, unknown, pending):
        _refused("P0002", _call, peer, _LEASE, key, uuid4())
    print("manager suspension races verified")
