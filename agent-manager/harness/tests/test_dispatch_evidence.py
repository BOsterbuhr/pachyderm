"""Validate the public synthetic example independently of any cluster or credentials."""
import json
from pathlib import Path
import unittest

from pach_harness.broker_step import TASK, _verify
from pach_harness.live_pach import _encode, _sha
from pach_harness.live_shell import _POLICY
from pach_harness.live_shell import _encode as encode_policy


class EvidenceTests(unittest.TestCase):
    def test_dispatch_example(self):
        path = Path(__file__).resolve().parents[2] / "evidence" / "dispatch.json"
        record = json.loads(path.read_bytes())
        self.assertEqual(set(record), {"proof", "state", "execution", "binding", "packet"})
        binding, reservation, delivery = _verify(record["binding"], record["proof"])
        self.assertEqual(_sha(_encode(record["packet"])), binding["packet_sha256"])
        self.assertEqual(record["packet"]["task_sha256"], _sha(TASK))
        self.assertEqual(record["state"], dict(state="claimed", claims=1, reservations=1,
                                               deliveries=1, receipt=dict(binding, reservation_id=reservation)))
        execution = record["execution"]
        self.assertRegex(execution["sandbox_id"], r"^[a-f0-9-]{36}$")
        self.assertEqual(execution, dict(sandbox_id=execution["sandbox_id"], deleted=True,
                                         delivery_id=delivery, policy_sha256=_sha(encode_policy(_POLICY)),
                                         result=dict(decision="HOLD", shortfall_m=100)))
