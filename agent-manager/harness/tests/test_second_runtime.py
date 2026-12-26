import json
import shutil
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pach_harness.host_adapter import VERSION
from pach_harness.journal import Journal
from pach_harness.store import Store
from second.demo import Review, _node, _SCRIPT


NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js required for the second runtime")
class SecondRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def open(self, free_m=400):
        store = Store(self.root / "tree.sqlite")
        self.addCleanup(store.close)
        journal = Journal(self.root / "journal.sqlite")
        self.addCleanup(journal.close)
        return Review(store, journal, free_m)

    def test_shortfall_and_exact_fit_use_the_same_host_contract(self):
        for free, result in ((400, "HOLD"), (500, "PASS")):
            with self.subTest(free=free):
                exercise = subprocess.run(
                    [sys.executable, "-B", "-S", "-W", "error", "-m", "second.demo", "--free-m", str(free)],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True, check=True, timeout=30)
                self.assertEqual(exercise.stderr, b"")
                summary = json.loads(exercise.stdout)
                self.assertEqual(summary["mode"], "simulation")
                self.assertEqual(summary["turns"], 9)
                self.assertEqual(summary["external_writes"], 0)
                self.assertTrue(summary["result"].startswith(result))
                self.assertIn(f"shortfall {500 - free}m", summary["result"])
                self.assertEqual(summary["job"], dict(id="j1", agent_id="a2", input_commit="c1",
                                                      output_commit="c2", pipeline="review-notes",
                                                      status="success"))

    def test_runtime_refuses_malformed_ineligible_and_oversized_steps(self):
        valid = dict(version=VERSION, tools=["spawn_agent"], remaining=9, free_m=400,
                     agent="Coordinator", history=[])
        self.assertEqual(json.loads(_node(valid))["name"], "spawn_agent")
        for changes in (dict(version="v2"), dict(tools=["complete"]), dict(history=[{}]),
                        dict(remaining=0), dict(remaining=True), dict(free_m=401),
                        dict(agent="Foreign"), dict(endpoint="synthetic")):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, "refused"):
                _node({**valid, **changes})
        raw = json.dumps(valid, separators=(",", ":")).encode()
        for payload in (b"\xff", b"{", raw + raw, b'{"free_m":400,' + raw[1:], b"x" * 16385):
            process = subprocess.run([NODE, _SCRIPT], env={}, cwd=self.root, input=payload,
                                     capture_output=True, timeout=5)
            self.assertEqual((process.returncode, process.stdout, process.stderr), (2, b"", b""))
        with self.assertRaisesRegex(ValueError, "Oversized"):
            _node(dict(valid, history=["x" * 16384]))

    def test_host_drops_refusals_partial_output_and_timeouts_before_dispatch(self):
        review = self.open()
        for code, stdout, stderr in ((2, b"private diagnostic", b""), (0, b"", b""),
                                    (0, b"x" * 4097, b""), (0, b"{}", b"private diagnostic")):
            child = subprocess.CompletedProcess([], code, stdout, stderr)
            with patch("second.demo.subprocess.run", return_value=child) as run:
                with self.assertRaisesRegex(RuntimeError, "^Runtime refused or returned an invalid response$"):
                    review.prepare()
                self.assertEqual(run.call_args.kwargs["env"], {})
                self.assertEqual(run.call_args.kwargs["timeout"], 5)
        with patch("second.demo.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 5)):
            with self.assertRaisesRegex(RuntimeError, "^Runtime unavailable$"):
                review.run()
        self.assertEqual(review.tree.context()[0], 0)
        self.assertEqual(review.journal.events("synthetic", review.tree.run_id), [])

    def test_host_rejects_extra_operations_role_changes_and_credentials(self):
        review = self.open()
        turn = review.prepare()
        request = json.loads(turn.request)
        sensitive = dict(request["arguments"], reason="token=synthetic")
        for response in (turn.request + turn.request, b'{"name":"complete",' + turn.request[1:],
                         b'{"refusal":true}', b"[]", b"\xff",
                         json.dumps(dict(request, actor="a2")).encode(),
                         json.dumps(dict(request, name="pfs_put")).encode(),
                         json.dumps(dict(request, arguments=sensitive)).encode()):
            with self.assertRaises(ValueError):
                review.deliver(replace(turn, request=response))
        with self.assertRaises(PermissionError):
            review.deliver(replace(turn, run_id="foreign"))
        child_request = dict(name="pfs_put", arguments=dict(args=dict(path="a", content="a"),
                                                            reason="Record the result."))
        with self.assertRaises(PermissionError):
            review.deliver(replace(turn, actor="a2", request=json.dumps(child_request).encode()))
        self.assertEqual(review.tree.store.remaining(turn.run_id), 9)
        self.assertEqual(review.journal.events("synthetic", turn.run_id), [])

    def test_restart_reuses_original_spawn_then_resumes_at_child(self):
        review = self.open()
        turn = review.prepare()
        review.deliver(turn)  # Response discarded.
        review.journal.close()
        review.tree.store.close()
        again = self.open()
        with patch("second.demo._node", side_effect=AssertionError("Unexpected execution")):
            self.assertEqual(again.deliver(turn)["result"], {"id": "a2"})
        events = again.journal.events("synthetic", turn.run_id)
        self.assertEqual([item["status"] for item in events], ["intent", "completed", "cached"])
        self.assertEqual(len({item["delivery_id"] for item in events}), 2)
        altered = json.loads(turn.request)
        altered["arguments"]["reason"] = "Different purpose"
        with self.assertRaisesRegex(ValueError, "already bound"):
            again.deliver(replace(turn, request=json.dumps(altered).encode()))
        self.assertEqual(again.tree.context()[1]["agent"]["name"], "Capacity")
        self.assertEqual(again.run()["turns"], 9)
        self.assertEqual(len(again.tree.snapshot()["agents"]), 2)
        self.assertEqual(again.tree.store.remaining(turn.run_id), 0)
        with self.assertRaisesRegex(ValueError, "different spec"):
            self.open(500)

    def test_missing_receipt_holds_following_turn_after_restart(self):
        review = self.open()
        turn = review.prepare()
        with patch.object(review.journal, "_finish", side_effect=OSError):
            with self.assertRaises(OSError):
                review.deliver(turn)
        again = self.open()
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            again.deliver(turn)
        with patch("second.demo._node", side_effect=AssertionError("Unexpected execution")):
            with self.assertRaisesRegex(RuntimeError, "reconciliation"):
                again.run()
        self.assertEqual(len(again.tree.snapshot()["events"]), 1)

    def test_runtime_refuses_changed_job_or_output_before_completion(self):
        review = self.open()
        for _ in range(6):
            review.deliver(review.prepare())
        _, context = review.tree.context()
        step = dict(version=VERSION, tools=["complete", "pfs_get"], remaining=context["remaining"],
                    free_m=400, agent="Capacity", history=context["history"])
        self.assertEqual(json.loads(_node(step))["name"], "complete")
        output = context["history"][-1]["result"]
        output["content"] += "unexpected"
        with self.assertRaisesRegex(RuntimeError, "refused"):
            _node(step)
        context["history"].pop()
        context["history"][-1]["result"]["input_commit"] = "c999"
        with self.assertRaisesRegex(RuntimeError, "refused"):
            _node(step)

    def test_cancellation_fences_pending_turn_and_stops_new_planning(self):
        review = self.open()
        turn = review.prepare()
        self.assertTrue(review.tree.cancel())
        with self.assertRaisesRegex(ValueError, "stale_checkpoint"):
            review.deliver(turn)
        with self.assertRaisesRegex(RuntimeError, "reconciliation"):
            review.run()
        self.assertEqual(len(review.tree.snapshot()["agents"]), 1)
