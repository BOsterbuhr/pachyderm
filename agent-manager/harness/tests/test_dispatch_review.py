"""Offline observer checks against the published synthetic dispatch."""

import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from pach_harness.dispatch_review import project_state
from pach_harness.live_pach import PachError


_EXAMPLE = Path(__file__).resolve().parents[2] / "evidence" / "dispatch.json"


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        example = json.loads(_EXAMPLE.read_bytes())
        self.binding, self.claim = example["binding"], example["state"]
        self.execution = example["execution"]

    def inspect(self, reply):
        client = Mock(return_value=reply)
        result = project_state(client, self.binding)
        client.assert_called_once_with("inspect", self.binding)
        return result

    def test_claim_without_durable_completion_holds_even_with_success_log(self):
        # The example has separate broker output. Its inspected state is only claimed.
        result = self.inspect(dict(self.claim, log="completed", token="private-test"))
        self.assertEqual(result, dict(
            tenant=self.binding["tenant"], project=self.binding["project"],
            dispatch_id=self.binding["dispatch_id"], attempt_id=self.binding["attempt_id"],
            state="claimed", reservations=1, deliveries=1, claims=1,
            outcome="unknown", guidance="hold", sandbox_deleted=None))

    def test_completed_has_no_payload_or_claim_identifiers(self):
        result = self.inspect(dict(self.claim, state="completed", execution=self.execution))
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["outcome"], "recorded")
        self.assertEqual(result["guidance"], "review")
        self.assertIs(result["sandbox_deleted"], True)
        self.assertEqual(set(result), set(self.inspect(self.claim)))
        text = json.dumps(result)
        for private in (self.claim["receipt"]["reservation_id"], self.binding["packet_sha256"],
                        self.execution["sandbox_id"], self.execution["delivery_id"],
                        self.execution["policy_sha256"], "shortfall_m", "HOLD"):
            self.assertNotIn(private, text)

    def test_pending_states(self):
        for state, reserved, delivered in (("bound", 0, 0), ("reserved", 1, 0), ("released", 1, 1)):
            with self.subTest(state=state):
                result = self.inspect(dict(state=state, reservations=reserved, deliveries=delivered,
                                           claims=0, receipt=self.claim["receipt"] if reserved else None))
                self.assertEqual((result["state"], result["outcome"]), (state, "pending"))
                self.assertIsNone(result["sandbox_deleted"])

    def test_rejects_unscoped_request_before_contact(self):
        client = Mock()
        for change in (dict(project=""), dict(tenant=None), dict(extra="private-test")):
            with self.assertRaises(ValueError):
                project_state(client, dict(self.binding, **change))
        client.assert_not_called()

    def test_mismatched_or_incomplete_server_evidence(self):
        receipt = self.claim["receipt"]
        invalid = [dict(receipt=dict(receipt, **update)) for update in (
            dict(tenant="foreign"), dict(project="foreign"), dict(attempt_id="0"*32),
            dict(spec_commit="1"*32), dict(schema=True), dict(reservation_id="bad"))]
        invalid += [dict(claims=True), dict(reservations=0), dict(receipt=None),
                    dict(state="completed"), dict(state="unrecognized")]
        invalid += [dict(state="completed", execution=dict(self.execution, **change))
                    for change in (dict(deleted=False), dict(delivery_id="bad"), dict(result={}))]
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.inspect(dict(self.claim, **change))

    def test_revocation_has_no_cached_result_or_retry(self):
        client = Mock(side_effect=[self.claim, PachError("inspect rejected (403)")])
        project_state(client, self.binding)
        with self.assertRaises(PachError):
            project_state(client, self.binding)
        self.assertEqual(client.call_count, 2)
