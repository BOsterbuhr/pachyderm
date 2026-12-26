"""Synthetic CHG-1842 negative controls. No target, model, credential or cluster is used."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness.archive import _public, _review
from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.journal import Journal
from pach_harness.live_pach import LivePach, RobotCredentials
from pach_harness.pilot import PilotTree, TRANSFORM
from pach_harness.store import Store

if __package__:
    from .test_live_pach import Cluster, ENDPOINT, PROJECT, VERSION
    from .test_pilot import ScriptedShell, request
    from .test_robot_transport import ROBOT, whoami
else:
    from test_live_pach import Cluster, ENDPOINT, PROJECT, VERSION
    from test_pilot import ScriptedShell, request
    from test_robot_transport import ROBOT, whoami


class ApprovalControls(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "grants.db"
        self.requester = Principal("shop", "fixture", "requester")
        self.approver = Principal("shop", "fixture", "approver")
        self.writer = Principal("shop", "fixture", "writer")
        self.controller = Principal("shop", "fixture", "controller")
        self.auditor = Principal("shop", "fixture", "auditor")
        self.roles = {self.requester: "requester", self.approver: "approver",
                      self.writer: "writer", self.controller: "controller", self.auditor: "auditor"}
        self.book = self.reopen()

    def reopen(self):
        return SimulatedGrants(self.path, "shop", "fixture", self.roles, clock=lambda: 1000)

    def approved(self, call):
        digest = self.book.propose(self.requester, "root", call, Scale())
        self.book.approve(self.approver, digest)
        return digest

    def test_substitution_cannot_lend_approval_to_corrected_call_after_restart(self):
        original = self.approved("child/1")
        send = Mock(return_value=200)
        with self.assertRaises(PermissionError):
            self.book.dispatch(self.writer, original, replace(Scale(), uid="U2"), send)
        book = self.reopen()
        self.assertEqual(book.propose(self.requester, "root", "child/1", Scale()), original)
        self.assertEqual(book.inspect(self.auditor, original)["state"], "revoked")
        corrected = book.propose(self.requester, "root", "child/2", Scale())
        self.assertNotEqual(original, corrected)
        for digest in (original, corrected):
            with self.assertRaises(PermissionError):
                book.dispatch(self.writer, digest, Scale(), send)
        send.assert_not_called()
        book.approve(self.approver, corrected)
        attempt = book.dispatch(self.writer, corrected, Scale(), send)
        send.assert_called_once_with(attempt, Scale())
        with self.assertRaises(ValueError):
            book.observe(self.auditor, original, attempt, Scale(), 200, True)
        self.assertEqual(book.inspect(self.auditor, corrected)["state"], "unknown")
        book.observe(self.auditor, corrected, attempt, Scale(), 200, False)
        self.assertEqual(self.reopen().inspect(self.auditor, corrected)["state"], "applied")

    def test_suspend_during_send_revokes_siblings_and_late_reply_cannot_overrule_audit(self):
        active, sibling = self.approved("child/1"), self.approved("sibling/1")
        pending = self.book.propose(self.requester, "root", "sibling/2", Scale())
        inflight = []

        def delayed_reply(attempt, request):
            # Interleave on another connection after consumption, before the writer returns.
            controller = self.reopen()
            inflight.extend(controller.suspend(self.controller, "root"))
            controller.observe(self.auditor, active, attempt, request, 429, False)
            return 200

        send = Mock(side_effect=delayed_reply)
        attempt = self.book.dispatch(self.writer, active, Scale(), send)
        self.assertEqual(inflight, [attempt])
        book = self.reopen()
        row = book.inspect(self.auditor, active)
        self.assertEqual((row["attempt"], row["state"], row["reply"], row["receipt"]),
                         (attempt, "rejected", 200, 429))
        with self.assertRaises(PermissionError):
            book.propose(self.requester, "root", "child/2", Scale())
        self.assertEqual(book.suspend(self.controller, "root", False), [])
        for digest in (sibling, pending):
            self.assertEqual(book.inspect(self.auditor, digest)["state"], "revoked")
            with self.assertRaises(PermissionError):
                book.approve(self.approver, digest)
        for digest in (active, sibling, pending):
            with self.assertRaises(PermissionError):
                book.dispatch(self.writer, digest, Scale(), send)
        send.assert_called_once_with(attempt, Scale())


class PilotControls(unittest.TestCase):
    def start(self, *, robot=False):
        store = self.enterContext(closing(Store(":memory:")))
        journal = self.enterContext(closing(Journal(":memory:")))
        self.cluster = Cluster()
        pach = LivePach(ENDPOINT, project=PROJECT, image=TRANSFORM, pachctl="/fake/pachctl",
                        credentials=RobotCredentials(**ROBOT) if robot else None)
        with patch.object(pach, "_cmd", self.cluster), patch.object(pach, "probe"):
            pach.provision()
        if not robot:
            pach._cmd = self.cluster
        self.tree = PilotTree.start(store, journal, ScriptedShell(), pach)
        self.tree.shell.reply = request("pfs_put", path="/report.md", content="Synthetic report")

    def calls(self):
        return self.tree.journal.events("pilot", self.tree.run_id)

    def check_blocked(self):
        before = self.tree.snapshot()
        launches = len(self.tree.shell.turns)
        with self.assertRaisesRegex(RuntimeError, "Call outcome unknown"):
            self.tree.step()
        with self.assertRaisesRegex(RuntimeError, "Call in flight or outcome unknown"):
            self.tree.step()
        self.assertEqual(self.tree.snapshot(), before)
        self.assertEqual(len(self.tree.shell.turns), launches + 1)
        self.check_incomplete()

    def check_call_trace(self, turn, tool, args):
        records = [r for r in self.calls() if r["call_id"] == f"{turn}/{tool}"]
        encoded = json.dumps(args, sort_keys=True, separators=(",", ":")).encode()
        digest = sha256(encoded).hexdigest()
        self.assertEqual([(r["actor"], r["tool"], r["args_sha256"]) for r in records],
                         [("a1", tool, digest)] * 3)
        self.assertEqual([r["status"] for r in records], ["intent", "unknown", "blocked"])
        self.assertEqual(records[0]["delivery_id"], records[1]["delivery_id"])
        self.assertNotEqual(records[0]["delivery_id"], records[2]["delivery_id"])

    def check_incomplete(self):
        report = _review(_public(self.tree.snapshot()))
        self.assertEqual(report["completeness"], "incomplete")
        self.assertEqual(report["target_effect"], "unknown")
        self.assertEqual(report["snapshot"]["jobs"], [])

    def test_native_repo_denial_is_neither_a_write_receipt_nor_a_retry(self):
        self.start(robot=True)
        # Successful identity preflight followed by a simulated permission failure.
        anonymous = b"error: no authentication metadata (try logging in)\n"
        cluster = json.dumps({"deployment_id": ROBOT["deployment_id"]}).encode()
        replies = [subprocess.CompletedProcess([], 0, VERSION * 2),
                   subprocess.CompletedProcess([], 1, b"", anonymous),
                   subprocess.CompletedProcess([], 0, cluster),
                   subprocess.CompletedProcess([], 0, whoami()),
                   subprocess.CalledProcessError(1, [], stderr=b"permission denied")]
        with patch("subprocess.run", side_effect=replies) as cli:
            self.check_blocked()
        self.check_call_trace(1, "pfs_put", self.tree.shell.reply["args"])
        self.assertEqual(cli.call_count, 5)
        self.assertEqual(cli.call_args.args[0][2:],
                         ["create", "repo", "evidence-a1", "--project", PROJECT])
        self.assertEqual(self.tree.snapshot()["artifacts"], [])
        self.assertNotIn(ROBOT["session_token"], json.dumps([self.tree.snapshot(), self.calls()]))

    def test_skipped_failed_or_killed_job_never_republishes_or_earns_success(self):
        for changes in ({"data_processed": "0", "data_skipped": "1"},
                        {"state": "JOB_FAILURE", "data_processed": "0", "data_failed": "1"},
                        {"state": "JOB_KILLED"}):
            with self.subTest(changes=changes):
                self.start()
                self.assertTrue(self.tree.step())
                source = self.tree.snapshot()["artifacts"][0]["commit"]
                self.tree.shell.reply = request("pps_run", pipeline="review-notes", commit=source)
                self.cluster.job_changes = changes
                self.check_blocked()
                commit = self.cluster.heads["tasks"]["commit"]["id"]
                self.check_call_trace(2, "wait", {"commit": commit})
                self.assertEqual(self.cluster.commands.count(("start", "commit")), 2)
                self.assertEqual(self.cluster.commands.count(("wait", "job")), 1)
                publish = [r["status"] for r in self.calls() if r["call_id"] == "2/publish"]
                self.assertEqual(publish, ["intent", "completed", "cached"])

    def test_cancel_during_sandbox_keeps_call_history_without_accepting_late_write(self):
        self.start()
        run = self.tree.shell.run

        def interrupt(**kwargs):
            receipt = run(**kwargs)
            self.tree.cancel()
            return receipt

        self.tree.shell.run = interrupt
        with self.assertRaisesRegex(RuntimeError, "superseded turn lease"):
            self.tree.step()
        self.assertFalse(self.tree.step())
        self.assertEqual([(r["call_id"], r["status"]) for r in self.calls()],
                         [("1/sandbox", "intent"), ("1/sandbox", "completed")])
        snapshot = self.tree.snapshot()
        events = [(e["agent_id"], e["kind"]) for e in snapshot["events"]]
        self.assertEqual(events, [("a1", "cancel")])
        self.assertEqual(snapshot["agents"][0]["status"], "cancelled")
        self.assertEqual(snapshot["sandbox_receipts"], [])
        self.assertNotIn(("start", "commit"), self.cluster.commands)
        self.check_incomplete()
