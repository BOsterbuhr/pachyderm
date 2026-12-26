"""B24 worker loss on the disposable manager-db sidecar, with no target."""
from contextlib import contextmanager
from multiprocessing import get_context
import os
from time import monotonic, sleep
from uuid import uuid4

from pach_harness.native_identity import Principal
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.postgres_suspension import Outstanding, PostgresSuspension


_MANAGER = Principal("controller", "alpha", "pam-tree-crash", "manager", "robot:manager")
_AFTER_BEGIN = 73


def _check(ok, step):
    if not ok:
        raise StoreError(step)


def _worker(connect, delivery, worker):
    class CrashStore(PostgresStore):
        @contextmanager
        def _transaction(self):
            with super()._transaction() as cur:
                cur.execute("SET LOCAL statement_timeout='5s'")
                yield cur
                cur.execute("""SELECT state,holder FROM pam.outbox
                               WHERE delivery_id=%s::uuid""", (delivery,))
                begun = cur.fetchone() == ("in_flight", worker)
            # Only here has the real dispatch transaction committed. Exit
            # before control returns to dispatch and can invoke its callback.
            if begun:
                os._exit(_AFTER_BEGIN)

    try:
        store = CrashStore(_MANAGER.tenant, _MANAGER.project, lambda: connect("tenant_a"))
        store.dispatch(delivery, worker, lambda _: os._exit(74), seconds=2)
    except Exception:
        os._exit(75)


def _crash_after_begin(connect, delivery, worker):
    # Spawn a clean interpreter with its own login, never an inherited socket.
    child = get_context("spawn").Process(target=_worker, args=(connect, delivery, worker))
    child.start()
    try:
        child.join(timeout=15)
        _check(child.exitcode == _AFTER_BEGIN, "worker missed post-commit exit")
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=3)
        if child.exitcode is not None:
            child.close()


def _wait_expired(store, delivery, worker):
    deadline = monotonic() + 6
    while True:
        with store._transaction() as cur:
            cur.execute("SET LOCAL statement_timeout='5s'")
            cur.execute("""SELECT expires_at<=clock_timestamp() FROM pam.outbox
                           WHERE delivery_id=%s::uuid AND holder=%s::uuid
                             AND state='in_flight' AND fence=1""", (delivery, worker))
            row = cur.fetchone()
        _check(row is not None, "missing committed attempt")
        if row == (True,):
            return
        _check(monotonic() < deadline, "lease did not expire")
        sleep(0.1)


def exercise(connect):
    def controller():
        return PostgresSuspension(PostgresStore(
            _MANAGER.tenant, _MANAGER.project, lambda: connect("tenant_a")))

    tree = controller()
    root = tree.open(_MANAGER, uuid4(), "a" * 64)
    leaf = tree.open(_MANAGER, uuid4(), "a" * 64, parent=root)
    epoch = tree.status(_MANAGER, leaf).epoch_id
    item = tree.authorize(_MANAGER, leaf, uuid4(), "b" * 64, uuid4(), epoch)
    delivery, worker = item.delivery_id, uuid4()
    _crash_after_begin(connect, delivery, worker)

    recovered = controller()
    _wait_expired(recovered.store, delivery, worker)
    abandoned = recovered.store.inspect(delivery)
    _check(abandoned.state == "in_flight" and abandoned.fence == 1 and abandoned.receipt_sha256 is None,
           "lost abandoned attempt")

    def verify_hold(store):
        _check(not store.search("pending") and store.search("held") == [abandoned], "expired attempt requeued")

    verify_hold(recovered.store)
    unresolved = (Outstanding(leaf, delivery, "in_flight"),)
    hold = recovered.suspend(_MANAGER, root)
    _check(hold.outstanding == unresolved and hold.status.blocked, "suspend lost abandoned attempt")
    verify_hold(recovered.store)
    resumed = controller().resume(_MANAGER, root, hold.status.hold_id)
    _check(resumed.outstanding == unresolved and not resumed.status.blocked, "resume lost abandoned attempt")

    store = controller().store
    verify_hold(store)
    try:
        with store._transaction() as cur:
            cur.execute("SELECT pam.finish_attempt(%s::uuid,%s::uuid,1::bigint,%s::pam.sha256)",
                        (delivery, worker, "c" * 64))
    except StoreError as error:
        _check(str(error) == "refused", "unexpected late finish error")
    else:
        raise StoreError("expired worker completed")

    callbacks = []
    try:
        store.dispatch(delivery, uuid4(), lambda _: callbacks.append("replay"))
    except StoreError as error:
        _check(str(error) == "conflict" and not callbacks, "abandoned delivery replayed")
    else:
        raise StoreError("abandoned delivery reclaimed")
    with store._transaction() as cur:
        cur.execute("""SELECT state,fence,holder FROM pam.events
                       WHERE delivery_id=%s::uuid ORDER BY seq""", (delivery,))
        _check(cur.fetchall() == [("queued", 0, None), ("leased", 1, worker), ("in_flight", 1, worker)],
               "unexpected abandoned delivery history")
    print("manager worker death after durable begin verified")
