"""B23 adapter fault injection. Real signatures and SQL run on the isolated sidecar."""
from dataclasses import replace
from hashlib import sha256
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness.grants import Principal as Actor, Scale
from pach_harness.native_identity import Principal
from pach_harness.postgres_scale import PostgresScale
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.postgres_suspension import PostgresSuspension
from pach_harness.scale_approval import ScaleApproval, ScaleVerifier, canonical_bytes
from pach_harness.stage_gateway import SimulatedRoute

if __package__:
    from .test_postgres_store import CALL, DELIVERY, DIGEST, REQUEST, RUN, session
else:
    from test_postgres_store import CALL, DELIVERY, DIGEST, REQUEST, RUN, session


class ScaleAdapterTests(TestCase):
    def setUp(self):
        self.manager = Principal("ctl", "shop", "review", "manager", "robot:ctl")
        self.writer = Actor("shop", "fixture", "writer")
        self.epoch, self.approval = uuid4(), uuid4()
        self.raw = canonical_bytes(ScaleApproval(
            "shop", "fixture", "review", RUN.hex, CALL.hex, self.epoch.hex, self.approval.hex,
            "requester", "approver", "writer", 120, 420, Scale()))
        self.digest = sha256(self.raw).hexdigest()
        self.binding = (self.approval, self.epoch, 420, self.digest)
        self.proof = (self.raw, b"fixture")
        self.route = SimulatedRoute(Mock(return_value=200), "stage-01", 0, 0, False)
        self.verify = self.enterContext(patch.object(ScaleVerifier, "verify", return_value=self.digest))

    def host(self, *dbs):
        store = PostgresStore("shop", "review", Mock(side_effect=[session(tenant="shop"), *dbs]))
        return PostgresScale(PostgresSuspension(store), object.__new__(ScaleVerifier))

    def row(self, state="queued", fence=0):
        return (RUN, DELIVERY, REQUEST, CALL, DIGEST, self.digest, state, fence, None)

    def db(self, *rows):
        db = session(*rows, tenant="shop")
        db.cur.fetchall.return_value = [self.binding]
        return db

    def simulate(self, host, submitted=Scale()):
        return host.simulate(self.manager, self.writer, DELIVERY, *self.proof, submitted, route=self.route)

    def test_wrong_or_ambiguous_binding_aborts_admission(self):
        for rows in ([], [self.binding] * 2, [(uuid4(), *self.binding[1:])],
                     [(self.approval, uuid4(), 420, self.digest)], [(*self.binding[:2], 421, self.digest)],
                     [(*self.binding[:3], "f" * 64)]):
            db = self.db((REQUEST, DIGEST), (DELIVERY,), self.row())
            db.cur.fetchall.return_value = rows
            with self.assertRaisesRegex(StoreError, "^denied$"):
                self.host(db).authorize(self.manager, *self.proof)
            db.rollback.assert_called_once()
            db.commit.assert_not_called()

    def test_rejection_commits_before_returning_error(self):
        db = self.db(self.row(), self.row("revoked", 1))
        with self.assertRaisesRegex(StoreError, "^denied$"):
            self.simulate(self.host(db), replace(Scale(), replicas=5.0))
        db.commit.assert_called_once()
        self.route.send_once.assert_not_called()

    def test_failed_rejection_does_not_contact_route_or_report_success(self):
        db = self.db(self.row(), self.row("revoked", 1))
        db.commit.side_effect = RuntimeError("private failure")
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            self.simulate(self.host(db), replace(Scale(), deployment="other"))
        self.route.send_once.assert_not_called()

    def _started(self, epoch, held):
        begin = self.db(self.row("in_flight", 1))
        status = self.db((REQUEST, DIGEST), (epoch, None, held))
        finish = self.db(self.row("unknown", 1))
        host = self.host(self.db(self.row()), self.db(self.row(), (1,)), begin, status, finish)
        return host, begin, finish

    def test_last_moment_withdrawal_or_epoch_change_cannot_send(self):
        for epoch, blocked, failures in (
            (uuid4(), False, [self.digest]),
            (self.epoch, True, [self.digest]),
            (self.epoch, False, [self.digest, ValueError("withdrawn")]),
        ):
            self.verify.side_effect = failures
            host, begin, finish = self._started(epoch, blocked)
            self.assertEqual(self.simulate(host).state, "unknown")
            begin.commit.assert_called_once()
            finish.commit.assert_called_once()
            self.route.send_once.assert_not_called()

    def test_reply_is_not_an_independent_receipt(self):
        host, begin, finish = self._started(self.epoch, False)
        self.assertEqual(self.simulate(host).state, "unknown")
        begin.commit.assert_called_once()
        self.route.send_once.assert_called_once()
        self.assertEqual(self.route.send_once.call_args.args[0].attempt, DELIVERY.hex)
        self.assertEqual(self.verify.call_count, 2)
        call, = [c for c in finish.cur.execute.call_args_list if "pam.finish_attempt" in c.args[0]]
        self.assertIsNone(call.args[1][-1])
        finish.commit.assert_called_once()
