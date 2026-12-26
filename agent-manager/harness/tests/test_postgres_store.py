"""DB-API fault injection. The two-login PostgreSQL check is in core/tests."""
import unittest
from unittest.mock import MagicMock, Mock
from uuid import uuid4

from pach_harness.postgres_store import PostgresStore, StoreError


REQUEST, CALL, RUN, DELIVERY, WORKER = [uuid4() for _ in range(5)]
DIGEST, PAYLOAD, RECEIPT = ("1" * 64, "2" * 64, "3" * 64)
REQUEST_ARGS = (REQUEST, DIGEST, CALL, PAYLOAD)


def row(state, generation=0, receipt=None):
    return (RUN, DELIVERY, REQUEST, CALL, DIGEST, PAYLOAD, state, generation, receipt)


def session(*results, tenant="alpha", durability=("on", "on")):
    db = MagicMock(autocommit=False)
    db.info.transaction_status = 0
    db.cur = db.cursor.return_value.__enter__.return_value
    db.cur.fetchone.side_effect = [durability, (tenant,), *results]
    return db


def store(*connections):
    return PostgresStore("alpha", "review", Mock(side_effect=[session(), *connections]))


class PostgresStoreTests(unittest.TestCase):
    def test_atomic_intent_and_delivery_with_parameters(self):
        db = session((RUN,), (DELIVERY,), row("queued"))
        item = store(db).enqueue(*REQUEST_ARGS)
        self.assertEqual(item.delivery_id, DELIVERY)
        self.assertEqual(item.run_id, RUN)
        calls = [c.args for c in db.cur.execute.call_args_list if len(c.args) == 2]
        self.assertEqual([params for _, params in calls],
                         [(2,), (REQUEST, "review", DIGEST), (RUN, CALL, PAYLOAD),
                          ("alpha", "review", DELIVERY)])
        for sql, params in calls[1:]:
            self.assertEqual(sql.count("%s::"), len(params))
            for value in params:
                self.assertNotIn(str(value), sql)
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_only_a_matching_prebound_run_can_enqueue(self):
        missing = session(None)
        with self.assertRaisesRegex(StoreError, "^denied$"):
            store(missing).enqueue_existing(RUN, *REQUEST_ARGS)
        missing.rollback.assert_called_once()
        missing.commit.assert_not_called()
        calls = missing.cur.execute.call_args_list
        self.assertFalse(any("open_run" in c.args[0] for c in calls))
        self.assertEqual(calls[-1].args[1], (CALL, PAYLOAD, "alpha", "review", RUN, REQUEST, DIGEST))
        bad = session((DELIVERY,), (uuid4(), *row("queued")[1:]))
        with self.assertRaisesRegex(StoreError, "^conflict$"):
            store(bad).enqueue_existing(RUN, *REQUEST_ARGS)
        bad.rollback.assert_called_once()
        bad.commit.assert_not_called()

    def test_second_insert_failure_rolls_back_and_redacts(self):
        db = session((RUN,), RuntimeError("private database message"))
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            store(db).enqueue(*REQUEST_ARGS)
        db.commit.assert_not_called()
        db.rollback.assert_called_once()
        db.close.assert_called_once()

    def test_wrong_tenant_or_schema_after_reconnect(self):
        failure = RuntimeError("incompatible version")
        failure.sqlstate = "55000"
        wrong = session(tenant="beta")
        incompatible = session()
        incompatible.cur.fetchone.side_effect = failure
        for db, code in ((wrong, "denied"), (incompatible, "refused")):
            with self.assertRaisesRegex(StoreError, "^" + code + "$"):
                store(db).enqueue(*REQUEST_ARGS)
            self.assertFalse(any("open_run" in c.args[0] for c in db.cur.execute.call_args_list))
            db.rollback.assert_called_once()
            db.close.assert_called_once()

    def test_constructor_requires_idle_non_autocommit_connection(self):
        for autocommit, status in ((True, 0), (False, 2)):
            db = session()
            db.autocommit = autocommit
            db.info.transaction_status = status
            with self.assertRaisesRegex(StoreError, "^unsafe_session$"):
                PostgresStore("alpha", "review", lambda: db)
            db.cursor.assert_not_called()
            db.close.assert_called_once()

    def test_unsafe_durability_refused_before_intent_or_begin(self):
        for settings in (("off", "on"), ("on", "off")):
            unsafe = session(durability=settings)
            with self.assertRaisesRegex(StoreError, "^unsafe_session$"):
                PostgresStore("alpha", "review", lambda: unsafe)
            lease = session(row("queued"), (1,))
            begin = session(durability=settings)
            attempt = Mock()
            with self.assertRaisesRegex(StoreError, "^unsafe_session$"):
                store(lease, begin).dispatch(DELIVERY, WORKER, attempt)
            executed = [c.args[0] for c in begin.cur.execute.call_args_list]
            self.assertIn("SET LOCAL synchronous_commit=on", executed)
            self.assertFalse(any("begin_attempt" in sql for sql in executed))
            begin.rollback.assert_called_once()
            begin.commit.assert_not_called()
            attempt.assert_not_called()

    def test_begin_uncertain_commit_never_invokes_callback(self):
        lease = session(row("queued"), (1,))
        begin = session(row("in_flight", 1))
        begin.commit.side_effect = IOError("lost ack")
        attempt = Mock()
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            store(lease, begin).dispatch(DELIVERY, WORKER, attempt)
        attempt.assert_not_called()
        lease.commit.assert_called_once()
        begin.close.assert_called_once()

    def test_lost_final_ack_never_invokes_callback_twice(self):
        lease = session(row("queued"), (1,))
        begin = session(row("in_flight", 1))
        finish = session(row("confirmed", 1, RECEIPT))
        finish.commit.side_effect = IOError("lost ack")
        attempt = Mock(return_value=RECEIPT)
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            store(lease, begin, finish).dispatch(DELIVERY, WORKER, attempt)
        attempt.assert_called_once()
        self.assertEqual(attempt.call_args.args[0].state, "in_flight")
        args = [c.args[1] for c in finish.cur.execute.call_args_list if "finish_attempt" in c.args[0]]
        self.assertEqual(args, [(DELIVERY, WORKER, 1, RECEIPT)])

    def test_ambiguous_result_after_committed_begin(self):
        for result in (None, "unverified", TimeoutError()):
            lease = session(row("queued"), (3,))
            begin = session(row("in_flight", 3))
            finish = session(row("unknown", 3))
            callback = Mock(side_effect=[result])
            outcome = store(lease, begin, finish).dispatch(DELIVERY, WORKER, callback)
            begin.commit.assert_called_once()
            begin.close.assert_called_once()
            callback.assert_called_once()
            self.assertEqual(outcome.state, "unknown")
            args = [c.args[1] for c in finish.cur.execute.call_args_list if "finish_attempt" in c.args[0]]
            self.assertEqual(args, [(DELIVERY, WORKER, 3, None)])

    def test_hold_search_is_bounded_and_scoped(self):
        db = session()
        db.cur.fetchall.return_value = [row("unknown", 1)]
        result = store(db).search("held", after=DELIVERY, limit=2)
        self.assertEqual(result[0].state, "unknown")
        self.assertEqual(db.cur.execute.call_args.args[1],
                         ("alpha", "review", "held", "held", DELIVERY, DELIVERY, 2))

    def test_malformed_parameters_do_not_reach_sql(self):
        manager = store()
        for fn in (lambda: manager.search("ready"), lambda: manager.search("pending", limit=True),
                   lambda: manager.inspect(str(DELIVERY)), lambda: manager.dispatch(DELIVERY, WORKER, None),
                   lambda: manager.dispatch(DELIVERY, WORKER, Mock(), seconds=301),
                   lambda: manager.enqueue(REQUEST, "changed", CALL, PAYLOAD)):
            with self.assertRaisesRegex(StoreError, "^invalid$"):
                fn()
        manager.connect.assert_called_once()
