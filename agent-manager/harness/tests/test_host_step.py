"""Offline host handoff tests. Only the packaged validator runs in a subprocess."""
from contextlib import closing, contextmanager, redirect_stdout, nullcontext
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import host_step as host
from pach_harness.live_pach import LivePach, PachError, _encode, _sha

if __package__:
    from . import test_live_pach as fixture
else:
    import test_live_pach as fixture


def call(tool, **args):
    return dict(tool=tool, args=args, reason="Review synthetic capacity.")


class Guest:
    def __init__(self):
        self.packets = []
        self.overrides = {}

    def run(self, *, source, payload):
        if source != host._VALIDATOR:
            raise AssertionError("Unexpected guest")
        self.packets.append(payload)
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", host._VALIDATOR],
                                input=_encode(payload), capture_output=True, env={}, timeout=5, check=True)
        envelope = host.live_shell._encode(dict(source=source, payload=payload))
        receipt = dict(sandbox_id=f"vm-{len(self.packets)}", sandbox=f"pam-{len(self.packets)}",
                       driver="vm", gateway="pam-vm", workspace="default", image=host.IMAGE,
                       version=host.live_shell.VERSION, revision=1, deleted=True,
                       policy_sha256=_sha(host.live_shell._encode(host.live_shell._POLICY)),
                       step_sha256=_sha(envelope), result=json.loads(result.stdout))
        return receipt | self.overrides

    def probe(self):
        pass


class HostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.guest = Guest()
        self.cluster = fixture.Cluster()

    def start(self, free=400):
        self.store = self.enterContext(closing(host.Store(":memory:")))
        self.journal = self.enterContext(closing(host.Journal(":memory:")))
        pach = LivePach(fixture.ENDPOINT, project=fixture.PROJECT, image=host.TRANSFORM)
        pach._cmd = self.cluster
        pach.provision()
        self.tree = host.HostTree.open(self.store, self.journal, lambda step_id: self.guest, pach,
                                       free, lambda *args: nullcontext())

    def step(self, tool, **args):
        proposal = dict(call(tool, **args), step_id=self.tree.prompt()["step_id"])
        self.tree.step(proposal)
        return proposal

    def rejected(self, tool, **args):
        before = self.tree.prompt()
        remaining = self.store.remaining(self.tree.run_id)
        count = len(self.guest.packets)
        with self.assertRaises(ValueError):
            self.step(tool, **args)
        self.assertEqual(before, self.tree.prompt())
        self.assertEqual(remaining, self.store.remaining(self.tree.run_id))
        self.assertEqual(count, len(self.guest.packets))

    def test_completion_requires_capacity_report_and_job_before_vm(self):
        self.start()
        self.assertNotIn("complete", self.tree.prompt()["tools"])
        self.rejected("complete", result="PASS")
        self.rejected("complete", result="HOLD")
        self.step("spawn_agent", name="Capacity", task="Check quota")
        for wrong in ("PASS", "HOLD or pass", "No decision", "HOLDING"):
            self.rejected("complete", result=wrong)
        self.step("complete", result="HOLD. Need 500m.")
        self.rejected("complete", result="HOLD")
        for wrong in ("PASS", "HOLD. PASS.", "# PASS\n\nHOLD.", "See attached"):
            self.rejected("pfs_put", path="/report.md", content=wrong)
        self.step("pfs_put", path="/report.md", content="# CHG-1842 capacity review\n\nHOLD. Short 100m.")
        self.rejected("complete", result="HOLD")
        self.step("pps_run", pipeline="review-notes", commit="c1")
        self.assertIn("complete", self.tree.prompt()["tools"])
        for change in (dict(status="failed"), dict(source_commit="0" * 32),
                       dict(output_commit="0" * 32), dict(data_processed=0)):
            snapshot = self.tree.snapshot()
            snapshot["jobs"][0].update(change)
            self.assertFalse(host._ready(snapshot, 400))
        self.rejected("complete", result="PASS")
        self.rejected("complete", result="HOLD. Actually pass.")
        self.step("complete", result="HOLD")
        self.assertIsNone(self.tree.prompt())

    def test_report_and_verified_job_cannot_replace_capacity_child(self):
        self.start(free=600)
        self.rejected("complete", result="PASS")
        self.step("spawn_agent", name="Reviewer", task="Check quota")
        self.rejected("spawn_agent", name="Capacity", task="Check quota")
        self.step("complete", result="PASS")
        self.rejected("pfs_put", path="/report.md", content="HOLD")
        self.step("pfs_put", path="/report.md", content="PASS")
        self.step("pps_run", pipeline="review-notes", commit="c1")
        self.rejected("complete", result="PASS")
        self.step("spawn_agent", name="Capacity", task="Check quota")
        self.rejected("complete", result="HOLD")
        self.step("complete", result="PASS")
        self.rejected("complete", result="HOLD")
        self.step("complete", result="PASS for capacity.")

    def test_artifacts_verified_before_prompt_and_readback(self):
        self.start()
        self.step("pfs_put", path="/report.md", content="HOLD")
        _, state = self.store.load(self.tree.run_id)
        state["artifacts"][0]["content"] = "HOLD. Altered."
        with patch.object(self.store, "load", return_value=(1, state)), patch.object(self.tree, "access") as access:
            with self.assertRaises(ValueError):
                self.tree.prompt()
            with self.assertRaises(ValueError):
                host._readback(self.root, self.tree)
            access.assert_not_called()

    def test_scope_and_aliases(self):
        self.start()
        self.step("pfs_put", path="/report.md", content="HOLD. Synthetic report")
        spawned = self.step("spawn_agent", name="Capacity", task="Check quota")
        frame = self.tree.prompt()
        self.assertEqual(frame["agent"]["id"], "a2")
        self.assertFalse(frame["files"])
        self.assertFalse({"pfs_get", "pfs_put", "pps_run"} & frame["tools"].keys())
        for invalid in [spawned, dict(call("pfs_get", commit="c1"), step_id=frame["step_id"])]:
            with self.assertRaises(ValueError):
                self.tree.step(invalid)
        self.assertEqual(len(self.guest.packets), 2)
        self.step("complete", result="HOLD")
        self.assertEqual(self.tree.prompt()["files"]["c1"]["owner"], "a1")
        self.step("pps_run", pipeline="review-notes", commit="c1")
        self.assertEqual(self.tree.prompt()["jobs"]["j1"]["output_commit"], "c2")
        self.step("pfs_get", commit="c2")
        visible = json.dumps([self.guest.packets, self.tree.prompt()])
        for secret in (self.tree.run_id, self.tree.pach.project, "00000000000000000000000000000001",
                       "sandbox_id", "vm-1", "spec_commit"):
            self.assertNotIn(secret, visible)

    def test_untrusted_or_stale_input_denied_before_vm_and_in_guest(self):
        self.start()
        frame = self.tree.prompt()
        request = dict(call("pfs_put", path="/report.md", content="HOLD. Synthetic"), step_id=frame["step_id"])
        for change in (dict(step_id="1" * 32), dict(actor="a1"), dict(tool="deploy"),
                       dict(reason="Bearer demo"), dict(reason="https://example.invalid"),
                       dict(reason="1" * 32), dict(reason="abc\nxyz"),
                       dict(args=dict(path="../report.md", content="HOLD. Data")),
                       dict(args=dict(path="/report.md", content="API_KEY=hidden")),
                       dict(args=dict(request["args"], project="other"))):
            proposal = request | change
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.tree.step(proposal)
                with self.assertRaises(ValueError):
                    host._validate(dict(frame, proposal=proposal))
        self.assertFalse(self.guest.packets)
        self.assertFalse(self.cluster.files)
        self.assertEqual(self.store.remaining(self.tree.run_id), 32)

    def test_wrong_vm_receipt_holds_before_pfs(self):
        for change in (dict(deleted=False), dict(deleted=1), dict(driver="docker"),
                       dict(image="python:latest"), dict(policy_sha256="0" * 64),
                       dict(step_sha256="0" * 64), dict(result=call("complete", result="PASS"))):
            with self.subTest(change=change):
                self.start()
                self.guest.overrides = change
                with self.assertRaises(PachError):
                    self.step("pfs_put", path="/report.md", content="HOLD. Synthetic only")
                self.assertFalse(self.tree.snapshot()["events"])
                self.assertFalse(self.cluster.files)

    def test_stale_lease_prevents_publication(self):
        self.start()
        original = self.guest.run

        def cancel(**kwargs):
            result = original(**kwargs)
            self.tree.cancel()
            return result

        self.guest.run = cancel
        with self.assertRaises(RuntimeError):
            self.step("pfs_put", path="/report.md", content="HOLD. Synthetic")
        self.assertFalse(self.cluster.files)

    def offline(self):
        """Run the production CLI path with every native transport replaced."""
        self.project = "pam-tree-123456abcd"
        self.case = self.root / self.project
        self.enterContext(patch.object(fixture, "PROJECT", self.project))
        self.enterContext(patch.dict(fixture.PIPELINE, project={"name": self.project}))
        self.enterContext(patch.object(host.live_shell, "LiveOpenShell", return_value=self.guest))
        self.enterContext(patch.object(host.native_pilot, "_admin",
                                       return_value=(self.root / "bin/pachctl", "a" * 32, "admin")))
        self.principals = []

        @contextmanager
        def robot(*args):
            self.principals.append("issue")
            try:
                yield "robot:pam-test", "c" * 32
            finally:
                self.principals.append("revoke")

        def transport(*args, **kwargs):
            if args[:2] == ("inspect", "project"):
                return _encode(dict(project={"name": self.project}, auth_info=dict(
                    roles=["projectWriter"], permissions=["PROJECT_CREATE_REPO"])))
            if args[:2] == ("inspect", "commit"):
                return self.cluster("wait", "commit", args[2], "--raw")
            return self.cluster(*args, **kwargs)

        def operator(cli, *args, token):
            if args[:2] == ("inspect", "pipeline"):
                return self.cluster(*args)
            return ""

        self.enterContext(patch.object(host.native_pilot, "robot", robot))
        self.enterContext(patch.object(host.native_pilot, "_grant", side_effect=lambda *a: nullcontext()))
        self.enterContext(patch.object(host.native_dispatch, "_remove_created_grants"))
        self.stop = self.enterContext(patch.object(host.native_dispatch, "_stop_created_pipeline"))
        self.read = self.enterContext(patch.object(host, "_read", side_effect=operator))
        self.enterContext(patch.object(host.RobotCredentials, "_verify"))
        self.enterContext(patch.object(LivePach, "_cmd", side_effect=transport))
        self.addCleanup(os.umask, os.umask(0o077))

    def drive(self, calls, *, free=400, resume=False):
        proposals = iter(calls)
        output = StringIO()

        class Proposals:
            def readline(self, limit):
                frame = json.loads(output.getvalue().splitlines()[-1])
                try:
                    proposal = next(proposals)
                except StopIteration:
                    return b""
                return _encode(dict(step_id=frame["step_id"], **proposal)) + b"\n"

        with redirect_stdout(output):
            result = host.run(self.root, self.project, free, resume, Proposals())
        return result, [json.loads(row) for row in output.getvalue().splitlines()]

    def test_native_cli_pauses_after_publication_and_resumes_exact_turn(self):
        self.offline()
        result, frames = self.drive([
            call("spawn_agent", name="Capacity", task="Review the 400m available quota"),
            call("complete", result="HOLD with a 100m shortfall"),
            call("inspect_agent", id="a2"),
            call("pfs_put", path="/report.md", content="HOLD. The shortfall is 100m."),
        ])
        self.assertEqual(result, {"status": "paused"})
        with self.assertRaises(ValueError):
            self.drive([], free=600, resume=True)
        result, continued = self.drive([
            call("pps_run", pipeline="review-notes", commit="c1"),
            call("pps_inspect", job="j1"),
            call("pfs_get", commit="c2"),
            call("complete", result="HOLD. No deployment."),
        ], resume=True)
        self.assertEqual(frames[-1], continued[0])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_provenance"], "unverified")
        self.assertEqual(frames[0]["model_provenance"], "unverified")
        self.assertEqual((result["agents"], result["turns"], result["jobs"]), (2, 8, 1))
        self.assertTrue(result["native_readback"])
        self.assertEqual(self.cluster.commands.count(("start", "commit")), 2)
        self.assertEqual(len({p["step_id"] for p in self.guest.packets}), 8)
        self.assertEqual(self.principals, ["issue", "revoke"] * 7)
        snapshot = json.loads((self.case / "snapshot.json").read_bytes())
        self.assertEqual(set(snapshot), {"run_id", "mode", "project", "events", "sandbox_receipts",
                                         "agents", "goal", "jobs", "artifacts"})
        self.assertFalse(host._review(host._public(snapshot))["gaps"])
        self.assertEqual(self.stop.call_count, 2)

    def test_cli_rejects_a_single_pass_without_spending_the_turn(self):
        self.offline()
        result, frames = self.drive([call("complete", result="PASS")], free=600)
        self.assertEqual(result, {"status": "paused"})
        self.assertEqual(frames[1], {"error": "invalid_or_stale_proposal"})
        self.assertEqual(frames[0], frames[2])
        self.assertFalse(self.guest.packets)
        self.assertFalse((self.case / "snapshot.json").exists())

    def test_quota_pass_and_duplicate_input(self):
        self.offline()
        with patch.object(host.sys, "stdin") as stdin, redirect_stdout(StringIO()) as output:
            stdin.buffer = BytesIO(b'{"tool":"x","tool":"y"}\n')
            code = host.main(["--native", "--runtime", str(self.root), "--project", self.project,
                              "--free-m", "600"])
        self.assertEqual(code, 0)
        self.assertIn("invalid_or_stale_proposal", output.getvalue())
        self.assertFalse(self.guest.packets)
        result, frames = self.drive([
            call("spawn_agent", name="Capacity", task="Review the 600m available quota"),
            call("complete", result="PASS. 100m remains."),
            call("pfs_put", path="/report.md", content="# CHG-1842 capacity review\n\nPASS. 100m remains."),
            call("pps_run", pipeline="review-notes", commit="c1"),
            call("complete", result="PASS for capacity. Synthetic check only."),
        ], free=600, resume=True)
        self.assertIn("600m", frames[0]["agent"]["task"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["jobs"], 1)

    def test_resume_stops_before_prompt_on_changed_turn_or_result(self):
        self.offline()
        self.drive([call("spawn_agent", name="Capacity", task="Check quota"),
                    call("complete", result="HOLD. Short by 100m."),
                    call("inspect_agent", id="a2")])
        changes = [
            (("sandbox_receipts", 0, "step_id"), "0" * 32),
            (("sandbox_receipts", 1, "step_sha256"), "0" * 64),
            (("agents", 1, "result"), "HOLD. Forged."),
            (("history", "a2", 0, "args", "result"), "HOLD. Forged."),
            (("history", "a1", 1, "result", "result"), "HOLD. Forged."),
            (("agents", 1, "task"), "Changed task"),
        ]
        with closing(sqlite3.connect(self.case / "tree.db", isolation_level=None)) as db:
            original = db.execute("SELECT state FROM runs").fetchone()[0]
            for keys, value in changes:
                with self.subTest(keys=keys):
                    state = target = json.loads(original)
                    for key in keys[:-1]:
                        target = target[key]
                    target[keys[-1]] = value
                    db.execute("UPDATE runs SET state=?", (json.dumps(state),))
                    with self.assertRaises(PachError):
                        self.drive([], resume=True)
            db.execute("UPDATE runs SET state=?", (original,))
        with closing(sqlite3.connect(self.case / "calls.db", isolation_level=None)) as db:
            query = "WHERE call_id='2/sandbox' AND status='completed'"
            raw = json.loads(db.execute("SELECT receipt FROM call_events " + query).fetchone()[0])
            raw["result"]["args"]["result"] = "HOLD. Forged."
            db.execute("UPDATE call_events SET receipt=? " + query, (json.dumps(raw),))
            with self.assertRaises(PachError):
                self.drive([], resume=True)
        self.assertEqual(self.principals, ["issue", "revoke"])
        self.assertEqual(len(self.guest.packets), 3)

    def test_pause_and_resume_after_wait_and_child_completion(self):
        self.offline()
        _, frames = self.drive([call("spawn_agent", name="Capacity", task="Check quota"),
                                call("list_agents"), call("wait_agent", id="a2"),
                                call("complete", result="HOLD")])
        _, resumed = self.drive([], resume=True)
        self.assertEqual(resumed[0], frames[-1])
        self.assertEqual(resumed[0]["last"]["agent"]["result"], "HOLD")

    def test_ctrl_c_reports_interruption_after_cleanup(self):
        self.offline()
        with patch.object(host.sys, "stdin") as stdin, redirect_stdout(StringIO()) as output:
            stdin.buffer.readline.side_effect = KeyboardInterrupt
            code = host.main(["--native", "--runtime", str(self.root), "--project", self.project,
                              "--free-m", "400"])
        self.assertEqual(code, 130)
        self.assertEqual(json.loads(output.getvalue().splitlines()[-1]),
                         dict(status="hold", reason="interrupted_check_original_case"))
        self.assertFalse(self.guest.packets)
        self.stop.assert_called_once()

    def test_unknown_outcome_blocks_resume(self):
        self.offline()
        self.guest.overrides = {"deleted": False}
        with self.assertRaises(PachError):
            self.drive([call("pfs_put", path="/report.md", content="HOLD. Data")])
        with self.assertRaises(PachError):
            self.drive([], resume=True)
        self.assertEqual(len(self.guest.packets), 1)
        self.assertFalse(self.cluster.files)
