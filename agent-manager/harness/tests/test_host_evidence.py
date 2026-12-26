"""Consistency checks on published synthetic traces, not independent attestations."""
from datetime import datetime
from pathlib import Path
import json
import unittest

from pach_harness.archive import _review
from pach_harness.host_step import _ready, _finding


ROOT = Path(__file__).resolve().parents[2] / "evidence"


def read(name):
    return json.loads((ROOT / name).read_bytes())


class HostEvidence(unittest.TestCase):
    def test_host_reviews(self):
        vms, projects = set(), set()
        for label, free, resume in (("HOLD", 400, None), ("PASS", 600, 4)):
            prefix = "host-" + label.lower()
            tree = read(prefix + ".json")
            checks = read(prefix + "-checks.json")
            self.assertEqual(_review(tree)["gaps"], [])
            self.assertTrue(_ready(tree, free))
            self.assertEqual(checks["decision"], label)
            self.assertEqual(checks["margin_m"], free - 2 * 250)
            self.assertEqual(checks["quota_free_m"], free)
            self.assertEqual(checks["resumed_after_turn"], resume)
            self.assertEqual(checks["model_provenance"], "unverified")
            self.assertEqual(tree["project"], checks["project"])
            projects.add(tree["project"])
            root, child = tree["agents"]
            self.assertEqual((root["name"], child["name"]), ("Coordinator", "Capacity"))
            self.assertEqual(child["parent_id"], root["id"])
            self.assertEqual(root["status"], "completed")
            _finding(root["result"], free)
            events = tree["events"]
            self.assertEqual([e["tool"] for e in events], [
                "spawn_agent", "complete", "inspect_agent", "pfs_put",
                "pps_run", "pps_inspect", "pfs_get", "complete"])
            for i, (event, receipt) in enumerate(zip(events, tree["sandbox_receipts"], strict=True), 1):
                self.assertEqual((event["seq"], receipt["seq"]), (i, i))
                self.assertEqual(receipt["agent_id"], event["agent_id"])
                self.assertIs(receipt["deleted"], True)
                vms.add(receipt["sandbox_id"])
            job, = tree["jobs"]
            result = checks["native_readback"]
            self.assertEqual(result["project"], tree["project"])
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["target_effect"], "unknown")
            self.assertEqual((result["reports"], result["jobs"], result["pipeline_version"]), (1, 1, 1))
            for key in ("stopped", "matched", "session_revoked"):
                self.assertIs(result[key], True)
            self.assertEqual(result["spec_commit"], job["spec_commit"])
            window, = result["job_times"]
            self.assertEqual(window["job"], job["id"])
            times = [datetime.fromisoformat(stamp) for stamp in (
                events[3]["at"], window["job_started_utc"], window["job_finished_utc"], events[4]["at"])]
            self.assertEqual(times, sorted(times))
        self.assertEqual(len(vms), 16)
        self.assertEqual(len(projects), 2)
