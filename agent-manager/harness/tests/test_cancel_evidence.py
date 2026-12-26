"""Offline consistency only. Never retry a retained attempt to check a receipt."""
from hashlib import sha256
import json
from pathlib import Path
import unittest

from pach_harness.cancel_probe import _TASK
from pach_harness.live_shell import _encode, _POLICY


class CancelEvidenceTests(unittest.TestCase):
    def test_unknown_outcome_stays_unknown_after_cleanup(self):
        path = Path(__file__).resolve().parents[2] / "evidence/cancellation.json"
        row = json.loads(path.read_bytes())
        self.assertEqual((row["gateway"], row["version"], row["driver"]), ("pam-vm", "0.1.10", "vm"))
        self.assertEqual((row["phase_at_cancel"], row["phase"]), ("executing", "cancelled"))
        self.assertTrue(row["synthetic"] and row["orphan_observed"] and row["cancel_requested"])
        self.assertEqual((row["outcome"], row["cleanup"]), ("unknown", "confirmed"))
        self.assertFalse(row["active_after"])
        self.assertTrue(row["replay_blocked"])
        self.assertRegex(row["attempt_id"], "^[a-f0-9]{32}$")
        self.assertRegex(row["sandbox_id"], "^[a-f0-9-]{36}$")
        self.assertEqual(row["step_sha256"], sha256(_encode(dict(source=_TASK, payload=None))).hexdigest())
        self.assertEqual(row["policy_sha256"], sha256(_encode(_POLICY)).hexdigest())
