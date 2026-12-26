"""B24: hold one read snapshot across both commits of a suspension cycle."""
from uuid import uuid4

from pach_harness.postgres_store import PostgresStore
from suspension_races import _GRANT, _OPEN, _PAUSE, _STATUS, _call, _check, _query, _refused


def exercise(connect):
    store = PostgresStore("alpha", "pam-snapshot", lambda: connect("tenant_a"))

    def open_run(parent=None):
        return _call(store, _OPEN, uuid4(), store.project, "a" * 64, parent)[0][0]

    root = open_run()
    child = open_run(root)
    leaf = open_run(child)
    original, = _call(store, _STATUS, leaf)
    _check(original[1:] == (None, False), "expected active leaf")
    delayed = (leaf, uuid4(), "b" * 64, uuid4(), original[0])

    # No threads or sleeps: the idle transaction has only read the old epoch.
    # Every _call opens a separate connection and commits before returning.
    with store._transaction() as snapshot:
        snapshot.execute("SET LOCAL statement_timeout='5s'")
        _check(_query(snapshot, "SHOW transaction_isolation") == [("repeatable read",)],
               "unexpected isolation level")
        _check(_query(snapshot, _STATUS, leaf) == [original], "incorrect starting snapshot")
        _check(_call(store, _PAUSE, child, True, None) == [], "unexpected pending attempt")
        _, hold, blocked = _call(store, _STATUS, child)[0]
        _check(hold is not None and blocked, "hold not committed")
        held, = _call(store, _STATUS, leaf)
        _check(held[1:] == (None, True) and held[0] != original[0], "leaf not suspended")
        _check(_call(store, _PAUSE, child, False, hold) == [], "unexpected resume report")
        active, = _call(store, _STATUS, leaf)
        _check(active[1:] == (None, False) and active[0] not in (original[0], held[0]),
               "resume did not advance epoch")
        _check(_query(snapshot, _STATUS, leaf) == [original], "snapshot did not stay stale")

        # The old transaction still sees a valid approval. A write conflict,
        # specifically SQLSTATE 40001, must prevent its first presentation.
        _refused("40001", _query, snapshot, _GRANT, *delayed)
        snapshot.connection.rollback()

    # The same approval in a fresh transaction fails the epoch check instead.
    _refused("P0002", _call, store, _GRANT, *delayed)
    rows = "SELECT call_id,state FROM pam.outbox WHERE run_id=%s::uuid"
    _check(not _call(store, rows, leaf), "stale authorization enqueued")
    fresh = (leaf, uuid4(), "b" * 64, uuid4(), active[0])
    _call(store, _GRANT, *fresh)
    _check(_call(store, rows, leaf) == [(fresh[1], "queued")], "new approval not admitted")
    _check(_call(store, _PAUSE, child, True, None) == [], "unexpected effect")
    _check(_call(store, rows, leaf) == [(fresh[1], "revoked")], "fixture left work pending")
    print("manager stale suspension snapshot verified")
