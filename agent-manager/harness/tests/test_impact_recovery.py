"""Verify pinned withdrawal state across independent readers, revocation and restart."""
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from pach_harness.impact_recovery import PersistentImpactIndex

if __package__:
    from . import test_impact as fixture
else:
    import test_impact as fixture


@unittest.skipUnless(shutil.which("openssl"), "Archive tests need OpenSSL")
class WithdrawalTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ImpactTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.ledger = self.f.root / "withdrawals"
        self.a = self.f.case("ops", "run-a")
        self.b = self.f.case("data", "run-b", output="4" * 32)
        self.peer = self.f.session("peer", tenant="team-b")
        self.other = self.f.case("peer-ops", "run-a", tenant="team-b", spec="e" * 32)
        self.cases = (self.a, self.b, self.other)

    def open(self, pin, *cases):
        return self.enterContext(closing(PersistentImpactIndex(
            cases or self.cases, authenticate=self.f.sessions.__getitem__,
            policy_path=self.f.policy, ledger_path=self.ledger, checkpoint=pin)))

    def test_restart_preserves_queues_and_enforces_current_revocation(self):
        idx = self.open(None)
        initial = idx.checkpoint
        report = idx.withdraw(self.f.manager, fixture.SOURCE)
        self.assertNotEqual(idx.checkpoint, initial)
        self.assertEqual(list(report["routes"]), ["data", "ops"])
        pin = idx.checkpoint
        idx.close()
        self.f.publish(revoked=["reader", "manager"])
        restored = self.open(pin, *reversed(self.cases))
        self.assertFalse(restored.lookup(self.peer, fixture.SOURCE)["withdrawn_locally"])
        with self.assertRaises(PermissionError):
            restored.lookup(self.f.reader, fixture.SOURCE)
        with self.assertRaises(PermissionError):
            restored.withdraw(self.f.manager, fixture.SPEC)
        self.f.publish()
        restored.rebuild()
        self.assertEqual(restored.lookup(self.f.reader, fixture.SOURCE), report)
        self.assertEqual(restored.withdraw(self.f.manager, fixture.SOURCE), report)
        self.assertFalse(restored.lookup(self.f.reader, fixture.SPEC)["withdrawn_locally"])
        self.assertEqual(restored.checkpoint, pin)
        self.assertNotIn(b"run-a", self.ledger.read_bytes())

    def test_new_process_recovers_previous_withdrawal(self):
        idx = self.open(None, self.a)
        idx.withdraw(self.f.manager, fixture.SPEC)
        idx.close()
        script = """
from contextlib import closing
from pathlib import Path
import sys
from pach_harness.impact import Admission, Revision
from pach_harness.impact_recovery import PersistentImpactIndex
from pach_harness.native_identity import Principal
root = Path(sys.argv[1])
case = Admission("team-a", "pam-archive-test", "ops", sys.argv[2], root / "ops", root / "trust")
actor = Principal("reader", case.tenant, case.project, "observer", "robot:reader")
with closing(PersistentImpactIndex([case], authenticate=lambda _: actor,
        ledger_path=root / "withdrawals", policy_path=root / "policy", checkpoint=sys.argv[3])) as idx:
    result = idx.lookup(None, Revision("spec", "review-notes", "3" * 32))
    print(result["withdrawn_locally"], list(result["routes"]))
"""
        output = subprocess.check_output(
            [sys.executable, "-B", "-S", "-W", "error", "-c", script, self.f.root,
             self.a.snapshot_sha256, idx.checkpoint], cwd=Path(__file__).resolve().parents[1], timeout=15)
        self.assertEqual(output, b"True ['ops']\n")

    def test_stale_process_rollback_and_missing_file_fail_closed(self):
        idx = self.open(None)
        old = self.ledger.read_bytes()
        stale = self.open(idx.checkpoint)
        idx.withdraw(self.f.manager, fixture.SPEC)
        with self.assertRaisesRegex(ValueError, "Stale"):
            stale.withdraw(self.f.manager, fixture.SOURCE)
        with self.assertRaisesRegex(ValueError, "Stale"):
            stale.lookup(self.f.reader, fixture.SPEC)
        with self.assertRaises(FileExistsError):
            self.open(None)
        self.ledger.write_bytes(old)
        with self.assertRaisesRegex(ValueError, "Stale"):
            idx.rebuild()
        with self.assertRaises(RuntimeError):
            idx.lookup(self.f.reader, fixture.SPEC)
        self.ledger.unlink()
        with self.assertRaises(FileNotFoundError):
            self.open(idx.checkpoint)
        self.assertFalse(self.ledger.exists())

    def test_changed_inventory_or_access_mode_cannot_revive_routing(self):
        idx = self.open(None)
        idx.withdraw(self.f.manager, fixture.SOURCE)
        for cases in ((self.a,), (replace(self.a, owner="new"), self.b, self.other),
                      (replace(self.a, tenant="foreign"), self.b, self.other)):
            with self.assertRaisesRegex(ValueError, "Changed impact inventory"):
                self.open(idx.checkpoint, *cases)
        key = self.f.pub.read_bytes()
        self.f.pub.write_bytes(key + b"\n")
        with self.assertRaisesRegex(ValueError, "Changed impact inventory"):
            idx.lookup(self.f.reader, fixture.SOURCE)
        self.f.pub.write_bytes(key)
        os.chmod(self.ledger, 0o644)
        with self.assertRaises(PermissionError):
            idx.lookup(self.f.reader, fixture.SOURCE)
        with self.assertRaises(PermissionError):
            self.open(idx.checkpoint)

    def test_write_failure_closes_projection_and_retains_previous_pin(self):
        idx = self.open(None)
        pin = idx.checkpoint
        with patch("pach_harness.impact_recovery.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                idx.withdraw(self.f.manager, fixture.SPEC)
        with self.assertRaises(RuntimeError):
            idx.lookup(self.f.reader, fixture.SPEC)
        self.assertEqual(idx.checkpoint, pin)
        idx.rebuild()
        self.assertFalse(idx.lookup(self.f.reader, fixture.SPEC)["withdrawn_locally"])
