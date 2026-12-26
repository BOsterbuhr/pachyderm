"""Checks for release at the trusted host and the native job boundary."""
import unittest
from unittest.mock import patch

from pach_harness.dispatch_pach import RegistrationPach
from pach_harness.live_pach import PachError, _encode

if __package__:
    from .test_live_pach import Cluster, PROJECT
else:
    from test_live_pach import Cluster, PROJECT


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Cluster()
        self.history = []
        self.receipt = {}
        self.client = RegistrationPach(project=PROJECT, manager=self.manager, pachctl="pachctl")
        self.client._cmd = self.cluster
        self.client.provision()

    def manager(self, action, body):
        self.history.append(action)
        if action == "bind":
            self.assertEqual(self.cluster.commands[-1], ("start", "commit"))
            self.receipt = dict(body, reservation_id="e" * 32)
            return {"state": "bound"}
        if action == "inspect":
            return {"receipt": self.receipt}
        self.assertEqual(action, "release")
        self.assertEqual(body["receipt"], self.receipt)
        return {"state": "released", "delivery_id": "f"*32}

    def submit(self):
        commit = self.client.submit(b"synthetic", lambda *args: self.history.append("saved"))
        self.assertEqual(self.history, ["saved", "bind"])
        self.cluster.job_changes["details"] = {
            "input": {"pfs": dict(project=PROJECT, repo="tasks", repo_type="user", name="tasks",
                                  branch="master", glob="/task.json", commit=commit)},
            "transform": self.client._job_transform(),
        }
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        return commit

    def test_release_after_verified_output_only(self):
        commit = self.submit()
        result = self.client.verify_and_release()
        self.assertEqual(result["job"], commit)
        self.assertEqual(result["output"], self.receipt)
        self.assertEqual(self.history[-2:], ["inspect", "release"])
        with self.assertRaises(PachError):
            self.client.submit(b"synthetic", lambda *args: None)
        with self.assertRaises(PachError):
            self.client.publish({})

    def test_denied_bind_prevents_put(self):
        with patch.object(self.client, "manager", return_value={"state": "denied"}):
            with self.assertRaises(PachError):
                self.client.submit(b"synthetic", lambda *args: None)
        self.assertNotIn(("put", "file"), self.cluster.commands)

    def test_no_release_after_invalid_job_or_provenance(self):
        self.submit()
        for invalid in ({"data_failed": "1"}, {"pipeline_version": "2"}, {"details": {}}):
            with self.subTest(invalid=invalid), patch.dict(self.cluster.job_changes, invalid):
                with self.assertRaises(PachError):
                    self.client.verify_and_release()
        self.cluster.output_changes["direct_provenance"] = []
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)

    def test_substitution_in_both_sources_cannot_override_prebinding(self):
        commit = self.submit()
        self.receipt.update(input_commit="a"*32)
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)

    def test_substitution_at_either_endpoint_denies_release(self):
        commit = self.submit()
        for raw in (_encode(dict(self.receipt, reservation_id="d"*32)), b"{}", _encode(self.receipt)+b"\n"):
            self.cluster.files["review-notes@" + commit] = ("/receipt.json", raw)
            with self.assertRaises(PachError):
                self.client.verify_and_release()
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        self.receipt = {}
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)
