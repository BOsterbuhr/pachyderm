"""B26 fault injection at the signed scale dispatch commit boundaries."""
from traceback import format_exception
from unittest import TestCase
from uuid import uuid4

from pach_harness.postgres_scale import ReconciliationRequired
from pach_harness.postgres_store import StoreError

if __package__:
    from . import test_postgres_scale as fixture
else:
    import test_postgres_scale as fixture


def _fail_statement(db, statement, sqlstate):
    def execute(sql, *args):
        if statement in sql:
            error = RuntimeError("private database detail")
            error.sqlstate = sqlstate
            raise error

    db.cur.execute.side_effect = execute


class ScaleUncertaintyTests(TestCase):
    def setUp(self):
        self.case = fixture.ScaleAdapterTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def reconcile(self, host, *, sends, connections):
        with self.assertRaises(ReconciliationRequired) as caught:
            self.case.simulate(host)
        error = caught.exception
        self.assertIsInstance(error, StoreError)
        self.assertEqual(str(error), "reconciliation_required")
        self.assertEqual(error.delivery_id, fixture.DELIVERY)
        self.assertNotIn("private", "".join(format_exception(error)))
        self.assertEqual(self.case.route.send_once.call_count, sends)
        self.assertEqual(host.tree.store.connect.call_count, connections)

    def test_expired_lease_after_send_is_not_a_refusal(self):
        host, begin, finish = self.case._started(self.case.epoch, False)
        _fail_statement(finish, "pam.finish_attempt", "55000")
        self.reconcile(host, sends=1, connections=6)
        begin.commit.assert_called_once()
        finish.rollback.assert_called_once()
        finish.commit.assert_not_called()

    def test_lost_finish_ack_does_not_repeat_contact(self):
        host, begin, finish = self.case._started(self.case.epoch, False)
        finish.commit.side_effect = ConnectionError("private commit failure")
        self.reconcile(host, sends=1, connections=6)
        begin.commit.assert_called_once()
        finish.commit.assert_called_once()

    def test_unexpected_confirmation_is_not_reported_as_success(self):
        host, begin, finish = self.case._started(self.case.epoch, False)
        confirmed = (*self.case.row("confirmed", 1)[:-1], "a" * 64)
        finish.cur.fetchone.side_effect = [("on", "on"), ("shop",), confirmed]
        self.reconcile(host, sends=1, connections=6)
        begin.commit.assert_called_once()
        finish.commit.assert_called_once()

    def test_role_withdrawal_prevents_contact_but_failed_finish_still_needs_reconciliation(self):
        host, begin, finish = self.case._started(self.case.epoch, False)
        self.case.verify.side_effect = [self.case.digest, ValueError("private role withdrawal")]
        _fail_statement(finish, "pam.finish_attempt", "55000")
        self.reconcile(host, sends=0, connections=6)
        begin.commit.assert_called_once()
        finish.rollback.assert_called_once()

    def test_lost_begin_ack_is_ambiguous_without_contact(self):
        host, begin, finish = self.case._started(self.case.epoch, False)
        begin.commit.side_effect = ConnectionError("private begin failure")
        self.reconcile(host, sends=0, connections=4)
        begin.commit.assert_called_once()
        finish.cur.execute.assert_not_called()

    def test_unavailable_dispatch_is_not_retried(self):
        lease = self.case.db(self.case.row(), (1,))
        lease.commit.side_effect = ConnectionError("private lease failure")
        self.reconcile(self.case.host(self.case.db(self.case.row()), lease), sends=0, connections=3)
        lease.commit.assert_called_once()

    def test_existing_unresolved_delivery_stops_at_preflight(self):
        for state in ("in_flight", "unknown"):
            with self.subTest(state=state):
                db = self.case.db(self.case.row(state, 1))
                self.reconcile(self.case.host(db), sends=0, connections=2)

    def test_mismatched_proof_cannot_disclose_an_unresolved_delivery(self):
        db = self.case.db(self.case.row("unknown", 1))
        db.cur.fetchall.return_value = [(uuid4(), *self.case.binding[1:])]
        with self.assertRaisesRegex(StoreError, "^denied$"):
            self.case.simulate(self.case.host(db))
        self.case.route.send_once.assert_not_called()

    def test_definite_rejections_before_begin_keep_their_errors(self):
        for operation, sqlstate, code in (("pam.lease", "P0002", "conflict"),
                                          ("pam.begin_attempt", "55000", "refused")):
            with self.subTest(operation=operation):
                lease = self.case.db(self.case.row(), (1,))
                dbs = [self.case.db(self.case.row()), lease]
                if operation == "pam.begin_attempt":
                    dbs.append(self.case.db())
                _fail_statement(dbs[-1], operation, sqlstate)
                host = self.case.host(*dbs)
                with self.assertRaises(StoreError) as caught:
                    self.case.simulate(host)
                self.assertIs(type(caught.exception), StoreError)
                self.assertEqual(str(caught.exception), code)
                self.assertEqual(host.tree.store.connect.call_count, len(dbs) + 1)
                dbs[-1].rollback.assert_called_once()
                self.case.route.send_once.assert_not_called()
