"""Host-side failure cases for B26. The isolated database runs the full signed path."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness.native_identity import Principal
from pach_harness.postgres_scale import ReconciliationRequired
from pach_harness.postgres_settlement import ScaleAuditor, ScaleOutcome, read_outcome, review_current
from pach_harness.postgres_store import PostgresStore, StoreError

if __package__:
    from .test_postgres_store import DELIVERY, RUN, row, session
else:
    from test_postgres_store import DELIVERY, RUN, row, session


_IDENTITY = ("shop_auditor", "shop_auditor", "pam_manager", "on", "on")
_TICKET, _AUDIT, _EVENT = "a" * 64, "c" * 64, uuid4()


class SettlementHostTests(TestCase):
    def setUp(self):
        self.viewer = Principal("viewer", "shop", "review", "observer", "user:reader")
        self.db = session()
        self.db.cur.fetchone.side_effect = [_IDENTITY]
        self.db.cur.fetchall.return_value = [("applied",)]
        self.connect = Mock(return_value=self.db)
        self.host = ScaleAuditor("review", self.connect, Path("approval"), Path("ticket"), Path("audit"))
        now = datetime.now(timezone.utc)
        self.proof = SimpleNamespace(
            delivery_id=DELIVERY, approval=SimpleNamespace(
                project="review", run_id=RUN.hex, call_id=uuid4().hex, approval_id=uuid4().hex,
                epoch_id=uuid4().hex, issued=100, expires=400),
            revision="b" * 64, digest="d" * 64, ticket_pin=_TICKET, audit_pin=_AUDIT, event_id=_EVENT,
            response=200, window_start=now - timedelta(minutes=2), response_time=now - timedelta(minutes=1),
            window_end=now)
        self.verify = self.enterContext(patch("pach_harness.postgres_settlement.verified_scale_evidence",
                                             return_value=self.proof))

    def observe(self):
        return self.host.observe(DELIVERY, Path("bundle"), approval=b"synthetic",
                                 approval_signature=b"signature", ticket_sha256=_TICKET, audit_sha256=_AUDIT)

    def test_scope_and_verification_precede_connection(self):
        self.proof.delivery_id = uuid4()
        with self.assertRaisesRegex(StoreError, "^denied$"):
            self.observe()
        self.proof.delivery_id = DELIVERY
        self.proof.approval.project = "foreign"
        with self.assertRaisesRegex(StoreError, "^denied$"):
            self.observe()
        self.verify.side_effect = ValueError("malformed")
        with self.assertRaises(ValueError):
            self.observe()
        self.connect.assert_not_called()

    def test_unsafe_login_and_durability_are_rejected(self):
        for index, wrong in enumerate(("dispatcher", "owner", "postgres", "off", "off")):
            identity = list(_IDENTITY)
            identity[index] = wrong
            self.db.cur.fetchone.side_effect = [tuple(identity)]
            with self.assertRaisesRegex(StoreError, "^unsafe_session$"):
                self.observe()
        self.db.commit.assert_not_called()
        self.assertFalse(any("scale_observe" in c.args[0] for c in self.db.cur.execute.call_args_list))

    def test_no_commit_on_ambiguous_or_unexpected_reply(self):
        for rows in ([], [("rejected",)], [("applied",)] * 2):
            self.db.cur.fetchone.side_effect = [_IDENTITY]
            self.db.cur.fetchall.return_value = rows
            with self.assertRaisesRegex(StoreError, "^refused$"):
                self.observe()
        self.db.commit.assert_not_called()

    def test_conflict_is_committed(self):
        self.db.cur.fetchall.return_value = [("conflict",)]
        self.assertEqual(self.observe(), "conflict")
        self.db.commit.assert_called_once()

    def test_lost_reply_returns_original_delivery_without_retry(self):
        self.db.commit.side_effect = ConnectionError("private")
        with self.assertRaises(ReconciliationRequired) as caught:
            self.observe()
        self.assertEqual(caught.exception.delivery_id, DELIVERY)
        self.assertNotIn("private", str(caught.exception))
        self.connect.assert_called_once()
        self.db.commit.assert_called_once()

    def read(self, records, state="unknown"):
        db = session(row(state), tenant="shop")
        db.cur.fetchall.return_value = records
        store = PostgresStore("shop", "review", Mock(side_effect=[session(tenant="shop"), db]))
        return read_outcome(store, self.viewer, DELIVERY)

    def test_conflict_requires_a_previously_begun_unknown_attempt(self):
        conflict = [("conflict", None, None, None, None)]
        self.assertEqual(self.read(conflict), ScaleOutcome("conflict"))
        for state in ("queued", "leased", "revoked", "in_flight", "confirmed"):
            with self.assertRaisesRegex(StoreError, "^refused$"):
                self.read(conflict, state)

    def test_current_review_rechecks_history_after_verification(self):
        first = ScaleOutcome("applied", 200, _TICKET, _AUDIT, _EVENT)
        conflict = ScaleOutcome("conflict")
        store = Mock(project="review")

        def review():
            return review_current(store, self.viewer, DELIVERY, Path("bundle"), approval=b"synthetic",
                                  approval_signature=b"signature", approver_key=Path("approval"),
                                  ticket_key=Path("ticket"), audit_key=Path("audit"),
                                  ticket_sha256=_TICKET, audit_sha256=_AUDIT)

        with patch("pach_harness.postgres_settlement.read_outcome", side_effect=[first, conflict]):
            self.assertEqual(review(), conflict)
        self.proof.audit_pin = "e" * 64
        with patch("pach_harness.postgres_settlement.read_outcome", return_value=first):
            self.assertEqual(review(), ScaleOutcome("unknown"))
        self.verify.side_effect = ValueError("gap")
        with patch("pach_harness.postgres_settlement.read_outcome", return_value=first):
            self.assertEqual(review(), ScaleOutcome("unknown"))
        self.connect.assert_not_called()

    def test_reader_requires_one_consistent_response(self):
        for status, code in (("applied", 200), ("rejected", 409), ("rejected", 429)):
            record = (status, code, _TICKET, _AUDIT, _EVENT)
            self.assertEqual(self.read([record]), ScaleOutcome(*record))
            for bad in ([], [record] * 2, [("conflict", *record[1:])], [("unknown", *record[1:])],
                        [(status, 204, *record[2:])], [(*record[:4], None)]):
                with self.assertRaisesRegex(StoreError, "^refused$"):
                    self.read(bad)
            with self.assertRaisesRegex(StoreError, "^refused$"):
                self.read([record], "in_flight")
