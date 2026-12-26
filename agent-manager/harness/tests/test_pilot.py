"""Exercise the pilot offline with a fake pachctl and a fixed Python fixture."""

from contextlib import closing
import hashlib
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from pach_harness.journal import Journal
from pach_harness.live_pach import LivePach
from pach_harness.live_shell import LiveShellError
from pach_harness.pilot import PilotTree, STEP, TRANSFORM
from pach_harness.store import Store

if __package__:
    from .test_live_pach import Cluster, ENDPOINT, PROJECT, SPEC
else:
    from test_live_pach import Cluster, ENDPOINT, PROJECT, SPEC


class ScriptedShell:
    def __init__(self):
        self.turns = []
        self.reply = None
        self.deleted = True

    def run(self, *, source, payload):
        if source != STEP:
            raise AssertionError("Unexpected sandbox program")
        self.turns.append(payload["agent"]["id"])
        if self.reply is None:
            # Only execute the packaged fixture. All context travels as JSON on stdin.
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", "-c", STEP],
                input=json.dumps(payload).encode(), capture_output=True, check=True,
                timeout=5, env={})
            call = json.loads(result.stdout)
        else:
            call = self.reply
        return dict(sandbox_id=f"fake-{len(self.turns)}", deleted=self.deleted, driver="vm",
                    endpoint="https://example.invalid", result=call)


def request(tool, **args):
    return dict(tool=tool, args=args, reason="Test the scoped operation.")


class PilotTests(unittest.TestCase):
    def start(self):
        store = self.enterContext(closing(Store(":memory:")))
        journal = self.enterContext(closing(Journal(":memory:")))
        self.cluster = Cluster()
        pach = LivePach(ENDPOINT, project=PROJECT, image=TRANSFORM)
        pach._cmd = self.cluster
        pach.provision()
        self.tree = PilotTree.start(store, journal, ScriptedShell(), pach)

    def step(self, tool, **args):
        self.tree.shell.reply = request(tool, **args)
        self.assertTrue(self.tree.step())

    def deny(self, call):
        before = self.tree.snapshot()
        commands = self.cluster.commands.copy()
        self.tree.shell.reply = call
        with self.assertRaises(ValueError):
            self.tree.step()
        self.assertEqual(self.cluster.commands, commands)
        self.assertEqual(self.tree.snapshot(), before)

    def test_checkpoint_cannot_replace_verified_report_contents(self):
        self.start()
        self.step("pfs_put", path="/report.md", content="HOLD")
        self.tree.verify_artifacts()
        snapshot = self.tree.snapshot()
        item = snapshot["artifacts"][0]
        item["content"] = "PASS"
        with patch.object(self.tree, "snapshot", return_value=snapshot):
            with self.assertRaisesRegex(ValueError, "checkpoint artifact"):
                self.tree.verify_artifacts()
        actor = snapshot["agents"][0]
        self.tree.owner = actor["id"]
        with self.assertRaisesRegex(ValueError, "PFS read mismatch"):
            self.tree._operation(snapshot, actor, "pfs_get", {"commit": item["commit"]})

    def test_packaged_review_links_turns_reports_and_jobs(self):
        self.start()
        while self.tree.step():
            pass
        out = self.tree.snapshot()
        agents = {a["name"]: a for a in out["agents"]}
        self.assertEqual(set(agents), {"Coordinator", "Scope", "Ticket", "Snapshot",
                                       "Capacity", "Recovery"})
        self.assertEqual({a["status"] for a in agents.values()}, {"completed"})
        self.assertEqual(agents["Ticket"]["parent_id"], agents["Scope"]["id"])
        self.assertIn("HOLD", agents["Coordinator"]["result"])
        self.assertIn("100m", agents["Coordinator"]["result"])
        events, receipts = out["events"], out["sandbox_receipts"]
        self.assertEqual(len(events), 26)
        self.assertEqual(self.tree.shell.turns, [e["agent_id"] for e in events])
        self.assertEqual(len({r["sandbox_id"] for r in receipts}), len(events))
        for event, receipt in zip(events, receipts, strict=True):
            self.assertEqual((receipt["seq"], receipt["agent_id"]), (event["seq"], event["agent_id"]))
            self.assertTrue(receipt["deleted"])
            self.assertFalse({"result", "endpoint"} & receipt.keys())

        artifacts = {item["id"]: item for item in out["artifacts"]}
        self.assertEqual(len(artifacts), 6)
        self.assertEqual(len(out["jobs"]), 3)
        self.assertEqual({j["agent_id"] for j in out["jobs"]},
                         {agents[n]["id"] for n in ("Capacity", "Recovery", "Coordinator")})
        for job in out["jobs"]:
            owner, cid = job["agent_id"], job["id"]
            report, output = artifacts[job["source_commit"]], artifacts[cid]
            self.assertEqual((job["project"], job["pipeline"], job["spec_commit"], job["image"]),
                             (PROJECT, "review-notes", SPEC, TRANSFORM))
            self.assertEqual((job["input_commit"], job["output_commit"], job["status"]),
                             (cid, cid, "success"))
            self.assertEqual((report["agent_id"], report["repo"], report["path"]),
                             (owner, f"evidence-{owner}", "/report.md"))
            self.assertEqual((output["agent_id"], output["repo"]), (owner, "review-notes"))
            packet = json.loads(output["content"])
            self.assertEqual((packet["run_id"], packet["actor"], packet["source_commit"]),
                             (out["run_id"], owner, report["commit"]))
            self.assertEqual(packet["sha256"], hashlib.sha256(report["content"].encode()).hexdigest())
            self.assertEqual(job["sha256"], hashlib.sha256(output["content"].encode()).hexdigest())
            self.assertEqual(self.cluster.files[f"tasks@{cid}"],
                             self.cluster.files[f"review-notes@{cid}"])
        self.assertFalse(self.tree.step())
        self.assertEqual(len(self.tree.shell.turns), len(events))

    def test_sibling_cannot_read_publish_inspect_or_cancel(self):
        for tool in ("pfs_get", "pps_run", "pps_inspect", "cancel_agent"):
            with self.subTest(tool=tool):
                self.start()
                self.step("spawn_agent", name="A", task="Prepare evidence")
                self.step("pfs_put", path="/report.md", content="A finding")
                report = self.tree.snapshot()["artifacts"][0]
                self.step("spawn_agent", name="B", task="Independent review")
                self.step("pps_run", pipeline="review-notes", commit=report["commit"])
                self.assertEqual(self.tree.context()[1]["agent"]["name"], "B")
                args = {"pfs_get": dict(commit=report["commit"]),
                        "pps_run": dict(commit=report["commit"], pipeline="review-notes"),
                        "pps_inspect": dict(job=self.tree.snapshot()["jobs"][0]["id"]),
                        "cancel_agent": dict(id=report["agent_id"])}
                self.deny(request(tool, **args[tool]))

    def test_parent_can_read_but_cannot_run_a_child_report(self):
        self.start()
        self.step("spawn_agent", name="Reporter", task="Prepare evidence")
        self.step("pfs_put", path="/report.md", content="Child finding")
        commit = self.tree.snapshot()["artifacts"][0]["commit"]
        self.step("pfs_get", commit=commit)
        self.step("complete", result="Done")
        self.assertEqual(self.tree.context()[1]["history"][-1]["result"]["content"], "Child finding")
        self.deny(request("pps_run", pipeline="review-notes", commit=commit))

    def test_no_caller_project_path_or_pipeline_override(self):
        write = request("pfs_put", path="/report.md", content="Review")
        for call in [
            dict(write, agent_id="a2"),
            request("pfs_put", **write["args"], project="pam-other"),
            request("pfs_put", path="/other.md", content="Review"),
            request("pfs_put", path="/../report.md", content="Review"),
            request("run_command", command="unavailable"),
        ]:
            with self.subTest(call=call):
                self.start()
                self.deny(call)
        self.start()
        self.step("pfs_put", **write["args"])
        commit = self.tree.snapshot()["artifacts"][0]["commit"]
        self.deny(request("pps_run", pipeline="other", commit=commit))

    def test_reused_sandbox_and_expired_lease_stop_before_publication(self):
        self.start()
        self.step("list_agents")
        first = self.tree.snapshot()["sandbox_receipts"][0]
        attempt = dict(first, result=request("pfs_put", path="/report.md", content="blocked"))
        with patch.object(self.tree.shell, "run", return_value=attempt):
            with self.assertRaisesRegex(RuntimeError, "Reused sandbox"):
                self.tree.step()
        self.assertEqual(self.cluster.files, {})
        self.start()
        with patch("pach_harness.store.time.time", return_value=100) as clock:
            def expire(**kwargs):
                clock.return_value = 1100
                return attempt
            with patch.object(self.tree.shell, "run", side_effect=expire):
                with self.assertRaisesRegex(RuntimeError, "Expired"):
                    self.tree.step()
        self.assertEqual(self.cluster.files, {})

    def test_unconfirmed_cleanup_discards_write(self):
        self.start()
        self.tree.shell.deleted = False
        before = self.tree.snapshot()
        with self.assertRaises(RuntimeError):
            self.step("pfs_put", path="/report.md", content="Unconfirmed")
        self.assertEqual(self.tree.snapshot(), before)
        self.assertEqual(self.cluster.files, {})

    def test_cleanup_failure_blocks_redispatch(self):
        self.start()
        with patch.object(self.tree.shell, "run", side_effect=LiveShellError("cleanup failed")) as run:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    self.tree.step()
            run.assert_called_once()
        calls = self.tree.journal.events("pilot", self.tree.run_id)
        self.assertEqual([c["status"] for c in calls], ["intent", "unknown", "blocked"])
        self.assertEqual(self.tree.snapshot()["events"], [])

    def test_binding_failure_blocks_upload_and_second_commit(self):
        self.start()
        binding = Mock(side_effect=OSError("Cannot save binding"))
        self.tree.pach.before_upload = binding
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.step("pfs_put", path="/report.md", content="Review")
        binding.assert_called_once_with(PROJECT, SPEC, "evidence-a1",
                                        self.cluster.heads["evidence-a1"]["commit"]["id"],
                                        len(b"Review"), hashlib.sha256(b"Review").hexdigest())
        self.assertEqual(self.cluster.commands.count(("start", "commit")), 1)
        self.assertNotIn(("put", "file"), self.cluster.commands)
        self.assertNotIn(("finish", "commit"), self.cluster.commands)
        self.assertEqual(self.tree.snapshot()["artifacts"], [])

    def test_checkpoint_interruption_reuses_confirmed_write(self):
        self.start()
        with patch.object(self.tree.store, "commit", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.step("pfs_put", path="/report.md", content="Review")
        self.assertEqual(self.tree.snapshot()["events"], [])
        self.assertTrue(self.tree.step())
        self.assertEqual(self.tree.shell.turns, ["a1"])
        self.assertEqual(self.cluster.commands.count(("start", "commit")), 1)
        self.assertEqual(len(self.tree.snapshot()["artifacts"]), 1)

    def test_mismatched_job_or_packet_never_records_success_or_republishes(self):
        for change in ({"job": "f" * 32}, {"output_commit": "e" * 32}, {"output": {"actor": "a2"}}):
            with self.subTest(change=change):
                self.start()
                self.step("pfs_put", path="/report.md", content="One finding")
                before = self.tree.snapshot()
                commit = before["artifacts"][0]["commit"]
                wait = self.tree.pach.wait
                with patch.object(self.tree.pach, "wait", side_effect=lambda cid: wait(cid) | change):
                    with self.assertRaises(ValueError):
                        self.step("pps_run", pipeline="review-notes", commit=commit)
                with self.assertRaises(ValueError):
                    self.tree.step()
                self.assertEqual(self.tree.snapshot(), before)
                self.assertEqual(self.cluster.commands.count(("start", "commit")), 2)
                self.assertEqual(self.cluster.commands.count(("wait", "job")), 1)


if __name__ == "__main__":
    unittest.main()
