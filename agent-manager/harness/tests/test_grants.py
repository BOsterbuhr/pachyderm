import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from pach_harness.grants import Principal, Scale, SimulatedGrants


class GrantTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "fixture.sqlite"
        self.now = 1000
        self.person = Principal("shop", "fixture", "pat")
        self.reviewer = replace(self.person, subject="ren")
        self.writer = replace(self.person, subject="gateway")
        self.auditor = replace(self.person, subject="audit")
        self.controller = replace(self.person, subject="control")
        self.roles = {self.person: "requester", self.reviewer: "approver",
                      self.writer: "writer", self.auditor: "auditor", self.controller: "controller"}
        self.book = self.reopen()
        self.digest = self.propose("call-1")

    def reopen(self):
        return SimulatedGrants(self.path, "shop", "fixture", self.roles, clock=lambda: self.now)

    def propose(self, call):
        return self.book.propose(self.person, "run", call, Scale())

    def test_exact_typed_request_and_substitution_burns_grant(self):
        self.assertEqual(self.propose("call-1"), self.digest)
        send = Mock()
        for i, change in enumerate(({"cluster": "production"}, {"replicas": 5.0}, {"previous": True},
                                    {"replicas": float("nan")}, {"operation": "delete"},
                                    {"uid": "replaced"}, {"resource_version": "R2"}, {"ticket": "other"})):
            bad = replace(Scale(), **change)
            with self.assertRaises(ValueError):
                self.book.propose(self.person, "run", "bad", bad)
            digest = self.propose(f"change-{i}")
            self.book.approve(self.reviewer, digest)
            for submission in (bad, Scale()):
                with self.assertRaises(PermissionError):
                    self.book.dispatch(self.writer, digest, submission, send)
            self.assertEqual(self.book.inspect(self.auditor, digest)["state"], "revoked")
        send.assert_not_called()

    def test_call_identity_and_persisted_request_are_bound(self):
        other = replace(self.person, subject="other")
        self.roles[other] = "requester"
        with self.assertRaises(PermissionError):
            self.book.propose(other, "run", "call-1", Scale())
        with self.assertRaises(PermissionError):
            SimulatedGrants(self.path, "shop", "fixture", {}).approve(self.reviewer, self.digest)
        self.book.approve(self.reviewer, self.digest)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE grants SET request=replace(request,'stage-01','production')")
        send = Mock()
        with self.assertRaises(PermissionError):
            self.reopen().dispatch(self.writer, self.digest, Scale(), send)
        send.assert_not_called()

    def test_identity_scope_revocation_expiry_and_separation(self):
        for principal in (replace(self.reviewer, tenant="other"), replace(self.reviewer, issuer="other")):
            self.roles[principal] = "approver"
            with self.assertRaises(PermissionError):
                self.book.approve(principal, self.digest)
        with self.assertRaises(PermissionError):
            SimulatedGrants(self.path, "other", "fixture", self.roles)
        with self.assertRaises(PermissionError):
            self.book.inspect(self.person, self.digest)
        self.roles[self.person] = "approver"
        with self.assertRaises(PermissionError):
            self.book.approve(self.person, self.digest)
        self.roles[self.person] = "requester"
        send = Mock()
        for i, revoked in enumerate((self.person, self.reviewer, None)):
            digest = self.propose(f"check-{i}")
            self.book.approve(self.reviewer, digest)
            if revoked:
                old = self.roles.pop(revoked)
            else:
                self.now += 300
            with self.assertRaises(PermissionError):
                self.book.dispatch(self.writer, digest, Scale(), send)
            if revoked:
                self.roles[revoked] = old
            with self.assertRaises(PermissionError):
                self.book.dispatch(self.writer, digest, Scale(), send)
        send.assert_not_called()

    def test_lost_response_restart_suspend_and_independent_receipt(self):
        self.book.approve(self.reviewer, self.digest)
        pending = self.propose("child")
        sent = []

        def lose_reply(attempt, request):
            sent.append((attempt, self.reopen().inspect(self.auditor, self.digest)))
            raise TimeoutError

        attempt = self.book.dispatch(self.writer, self.digest, Scale(), lose_reply)
        self.assertEqual(sent[0][0], attempt)
        self.assertEqual(sent[0][1]["state"], "unknown")
        self.assertEqual(sent[0][1]["attempt"], attempt)
        book = self.reopen()
        self.assertEqual(book.suspend(self.controller, "run"), [attempt])
        with self.assertRaises(PermissionError):
            self.propose("blocked")
        book.suspend(self.controller, "run", False)
        with self.assertRaises(PermissionError):
            book.approve(self.reviewer, pending)
        fresh = self.propose("new")
        book.approve(self.reviewer, fresh)
        for digest in (self.digest, fresh):
            with self.assertRaises(PermissionError):
                book.dispatch(self.writer, digest, Scale(), lose_reply)
        self.assertEqual(len(sent), 1)
        with self.assertRaises(PermissionError):
            book.observe(self.writer, self.digest, attempt, Scale(), 200, True)
        for token, request, status in (("wrong", Scale(), 200), (attempt, Scale(uid="other"), 200),
                                       (attempt, Scale(), 500)):
            with self.assertRaises(ValueError):
                book.observe(self.auditor, self.digest, token, request, status, True)
        self.assertEqual(book.inspect(self.auditor, self.digest)["state"], "unknown")
        for _ in range(2):
            book.observe(self.auditor, self.digest, attempt, Scale(), 200, False)
        row = self.reopen().inspect(self.auditor, self.digest)
        self.assertEqual((row["state"], row["receipt"], row["ready"]), ("applied", 200, 0))
        with self.assertRaises(ValueError):
            book.observe(self.auditor, self.digest, attempt, Scale(), 409, True)

    def test_reply_alone_never_closes_and_health_never_proves_success(self):
        for status in (409, 429):
            digest = self.propose(f"case-{status}")
            self.book.approve(self.reviewer, digest)
            attempt = self.book.dispatch(self.writer, digest, Scale(), Mock(return_value=200))
            row = self.book.inspect(self.auditor, digest)
            self.assertEqual((row["reply"], row["state"]), (200, "unknown"))
            self.book.observe(self.auditor, digest, attempt, Scale(), status, True)
            self.assertEqual(self.book.inspect(self.auditor, digest)["state"], "rejected")

    def test_suspension_fences_approved_grant_then_concurrent_delivery(self):
        self.book.approve(self.reviewer, self.digest)
        self.book.suspend(self.controller, "run")
        self.reopen().suspend(self.controller, "run", False)
        send = Mock(return_value=200)
        with self.assertRaises(PermissionError):
            self.book.dispatch(self.writer, self.digest, Scale(), send)
        send.assert_not_called()
        fresh = self.propose("fresh")
        self.book.approve(self.reviewer, fresh)

        def dispatch(_):
            try:
                return self.book.dispatch(self.writer, fresh, Scale(), send)
            except PermissionError:
                return None

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(bool(x) for x in pool.map(dispatch, range(2))), 1)
        send.assert_called_once()
