"""B29. Reconcile signed windows across suspension, lost replies and new attempts."""
from copy import deepcopy
import shutil
import unittest
from unittest.mock import patch

from pach_harness import target_audit
from pach_harness.grants import Principal, Scale
from pach_harness.stage_gateway import SimulatedRoute, simulate_scale

if __package__:
    from . import test_target_audit as fixture
else:
    import test_target_audit as fixture


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class SignedRecoveryQualification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Reuse the signed window generator without inheriting its test cases or
        # sharing a signer directory with a separately scheduled test class.
        class Scenario(fixture.TargetAuditTests):
            pass

        cls.scenario = Scenario
        cls.addClassCleanup(Scenario.doClassCleanups)
        Scenario.setUpClass()

    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Unexpected network call")))
        f = self.f = self.scenario()
        self.addCleanup(f.doCleanups)
        f.setUp()  # One approved conditional patch with a lost response.
        self.run = f.ticket["run"]
        self.attempt = f.event["attempt"]
        self.controller = Principal("shop", "fixture", "controller")
        f.roles[self.controller] = "controller"
        self.route = SimulatedRoute(f.send, "stage-01", 0, 0, False)

    def approve(self, call):
        f = self.f
        digest = f.reopen().propose(f.requester, self.run, call, Scale())
        f.reopen().approve(f.approver, digest)
        return digest

    def deliver(self, digest):
        f = self.f
        return simulate_scale(f.reopen(), f.writer, digest, Scale(), route=self.route)

    def test_signed_recovery_while_suspended_cannot_resume_or_reuse_sibling(self):
        f = self.f
        sibling = self.approve("sibling")
        self.assertEqual(f.reopen().suspend(self.controller, self.run), [self.attempt])
        f.event["responseStatus"]["code"] = 429
        f.audit["lost"] = 1
        self.assertEqual(f.check()["coverage"], "gap")
        self.assertEqual(f.row()["state"], "unknown")
        f.audit["lost"] = 0
        pins = f.export()
        del f.roles[f.auditor]
        with self.assertRaises(PermissionError):
            target_audit.reconcile(f.bundle, grants=f.reopen(), auditor=f.auditor, **pins)
        f.roles[f.auditor] = "auditor"
        self.assertEqual(f.row()["state"], "unknown")
        report = target_audit.reconcile(f.bundle, grants=f.reopen(), auditor=f.auditor, **pins)
        self.assertEqual((report["target_effect"], report["accepted_responses"]), ("rejected", 0))
        with self.assertRaises(PermissionError):
            f.reopen().propose(f.requester, self.run, "new", Scale())
        self.assertEqual(f.reopen().suspend(self.controller, self.run, False), [])
        for digest in (sibling, f.digest):
            with self.assertRaises(PermissionError):
                self.deliver(digest)
        self.assertEqual(f.reopen().inspect(f.auditor, sibling)["state"], "revoked")
        f.send.assert_called_once()

    def test_old_signed_window_cannot_resolve_a_new_attempt_on_the_same_ticket(self):
        f = self.f
        f.event["responseStatus"]["code"] = 409
        self.assertEqual(f.check()["target_effect"], "rejected")
        fresh = self.approve("fresh")
        second = self.deliver(fresh)
        self.assertNotEqual(second, self.attempt)
        self.assertEqual(f.check()["target_effect"], "rejected")
        self.assertEqual(f.reopen().inspect(f.auditor, fresh)["state"], "unknown")

        # Even a newly signed ticket cannot transfer the old attempt's receipt.
        f.ticket["expected"]["grant"] = fresh
        f.event["responseStatus"]["code"] = 200
        self.assertEqual(f.check()["coverage"], "conflict")
        self.assertEqual(f.reopen().suspend(self.controller, self.run), [second])
        self.assertEqual(f.reopen().suspend(self.controller, self.run, False), [second])
        waiting = self.approve("waiting")
        with self.assertRaises(PermissionError):
            self.deliver(waiting)

        # Extra successful writes in the same signed window also keep the hold.
        f.ticket["expected"]["attempt"] = f.event["attempt"] = second
        f.ticket["expected"]["auditID"] = f.event["auditID"] = "cafecafe-0000-4000-8000-000000000001"
        extra = deepcopy(f.event)
        extra.update(seq=2, attempt=self.attempt, auditID="cafecafe-0000-4000-8000-000000000002")
        f.audit.update(events=[f.event, extra], count=2)
        report = f.check()
        self.assertEqual((report["decision"], report["accepted_responses"], report["unmatched_writes"]),
                         ("hold", 2, 1))
        self.assertEqual(f.reopen().inspect(f.auditor, fresh)["state"], "unknown")
        f.audit.update(events=[f.event], count=1)
        self.assertEqual(f.check()["target_effect"], "applied")
        row = f.reopen().inspect(f.auditor, fresh)
        self.assertEqual((row["attempt"], row["receipt"], row["ready"]), (second, 200, 0))
        self.assertEqual(f.row()["receipt"], 409)
        with self.assertRaises(PermissionError):
            self.deliver(self.approve("forbidden"))
        self.assertEqual([call.args[0].attempt for call in f.send.call_args_list], [self.attempt, second])
