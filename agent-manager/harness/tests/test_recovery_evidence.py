"""Consistency checks on reviewed, unsigned synthetic recovery records."""
import json
from pathlib import Path
import unittest

from pach_harness.broker_step import _verify
from pach_harness.dispatch_review import project_state
from pach_harness.live_pach import _encode, _sha
from pach_harness.live_shell import _POLICY, _encode as encode_policy


class RecoveryEvidenceTests(unittest.TestCase):
    def test_distinct_recovered_jobs(self):
        path = Path(__file__).resolve().parents[2] / "evidence" / "recovery.json"
        data = json.loads(path.read_bytes())
        self.assertEqual(set(data), {"pod_replacement", "host_resume", "lost_release_reply"})
        results = set()
        jobs = set()
        deliveries = set()
        for mode, case in data.items():
            with self.subTest(mode=mode):
                binding, reservation, delivery = _verify(case["binding"], case["proof"])
                state = case["readback"]
                execution = state["execution"]
                sandbox = execution["sandbox_id"]
                self.assertRegex(sandbox, r"^[a-f0-9-]{36}$")
                self.assertEqual(execution, dict(delivery_id=delivery, deleted=True, sandbox_id=sandbox,
                                                 policy_sha256=_sha(encode_policy(_POLICY)),
                                                 result=dict(decision="HOLD", shortfall_m=100)))
                claimed = dict(state="claimed", receipt=dict(binding, reservation_id=reservation),
                               reservations=1, deliveries=1, claims=1)
                self.assertEqual(_encode(state), _encode(dict(claimed, state="completed", execution=execution)))
                results.add(sandbox)
                jobs.add(case["proof"]["job"])
                deliveries.add(delivery)
                if mode == "pod_replacement":
                    self.assertEqual(set(case), {"binding", "proof", "readback", "pod_uid_sha256",
                                                 "pending", "review"})
                    hashes = case["pod_uid_sha256"]
                    self.assertEqual(len(hashes), 3)
                    self.assertEqual(len(set(hashes)), 3)
                    for digest in hashes:
                        self.assertRegex(digest, r"^[a-f0-9]{64}$")
                    self.assertEqual(project_state(lambda *_: claimed, binding), case["pending"])
                    self.assertEqual(project_state(lambda *_: state, binding), case["review"])
                    self.assertEqual(case["pending"]["guidance"], "hold")
                    self.assertEqual(case["review"]["guidance"], "review")
                else:
                    self.assertEqual(set(case), {"binding", "proof", "readback"})
        self.assertEqual((len(results), len(jobs), len(deliveries)), (3, 3, 3))
