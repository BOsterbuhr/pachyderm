"""MCP native graph checks with simulated job propagation and worker connections."""
from contextlib import contextmanager
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from pach_harness import chat_adapter, chat_bridge
from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.mcp_pps import NativeRun, name
from test_chat_persistent import LivePachctl, node
from test_chat_pps import CID, NEXT, TID, inputs


GRAPH = {"load": [], "count": ["load"], "sum": ["load"], "report": ["count", "sum"]}


def packet(tid=TID, active=GRAPH):
    return dict(id=CID, turn_id=tid, active=list(active), outputs={},
                plan={"load": "print('synthetic task')"}, prompt="Compute totals")


def check():
    pass


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.p = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.cli = LivePachctl()
        self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.enterContext(patch.object(chat_bridge, "exchange", self.exchange))
        self.calls = []

    @contextmanager
    def exchange(self, cid, role, commit, check, *, naming):
        # Reconstruct the worker's offer from the upstream records of its datum.
        key = naming(cid, role) + "@" + commit
        offered = json.loads(self.cli.files[key + ":/turn.json"])
        result = offered["outputs"].pop(role)
        replies = []
        self.calls.append((role, set(offered["outputs"])))
        yield offered, replies.append
        self.assertEqual(replies, [result])

    def submit(self, graph, tid=TID, active=None):
        run = NativeRun(self.p, graph)
        payload = packet(tid, graph if active is None else active)
        self.assertEqual(run.start(payload, check), run.commit)
        for role in payload["active"]:
            record = node(tid, role)
            compute = Mock(return_value=record)
            self.assertEqual(run.step(role, check, compute), record)
            compute.assert_called_once_with()
        run.finish()
        return run

    def test_fan_in_new_steps_and_inactive_pipelines_share_history(self):
        first = self.submit({"load": []})
        original = self.cli.files.copy()
        self.calls.clear()
        second = self.submit(GRAPH, NEXT)
        self.assertEqual(self.calls, [("load", set()), ("count", {"load"}), ("sum", {"load"}),
                                      ("report", {"load", "count", "sum"})])
        for role, parents in GRAPH.items():
            spec = second.specs[role]
            self.assertEqual([item["repo"] for item in inputs(spec)],
                             [name(CID, p) for p in parents or ["in"]])
            self.assertEqual(spec["transform"]["cmd"][-4], Path(chat_adapter.__file__).read_text())
            self.assertNotIn("synthetic task", json.dumps(spec))
            self.assertTrue(spec["autoscaling"])
            prefix = name(CID, role) + "@" + second.commit
            self.assertEqual(self.cli.files[prefix + ":/output.txt"], node(NEXT, role)["text"].encode())
        self.cli.waited.clear()
        self.calls.clear()
        third = self.submit(GRAPH, "d" * 32, ["load"])
        self.assertEqual(self.calls, [("load", set())])
        self.assertEqual(len(self.cli.waited), 4)
        self.assertEqual(len({first.commit, second.commit, third.commit}), 3)
        self.assertEqual(first.pins["load"], third.pins["load"])
        self.assertEqual(second.pins, third.pins)
        self.assertTrue(all(self.cli.files[k] == value for k, value in original.items()))
        self.assertEqual(self.cli.writes.count(("create", "repo")), 1)
        self.assertEqual(self.cli.writes.count(("create", "pipeline")), 4)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 3)
        self.assertEqual(self.cli.updates, [])

    def test_wide_cross_uses_pps_mount_order(self):
        graph = {r: [] for r in "abcdefghijk"}
        graph["join"] = list(graph)
        run = self.submit(graph)
        sources = inputs(run.specs["join"])
        self.assertEqual([s["name"] for s in sources], sorted(f"p{i}" for i in range(11)))
        self.assertEqual({s["repo"] for s in sources}, {name(CID, r) for r in graph["join"]})

    def test_bad_graph_or_incomplete_active_set_is_refused_before_writes(self):
        for graph in [{}, {"in": []}, {"input": []}, {"bad/etc": []}, {"a": ["a"]}, {"a": ["b"], "b": ["a"]},
                      {"a": [], "b": ["a", "a"]}, {r: [] for r in "abcdefghijklm"}]:
            with self.subTest(graph=graph), self.assertRaises(PipelineError):
                NativeRun(self.p, graph)
        for roles in [[], ["load", "load"], ["other"], ["load", "count", "report"]]:
            with self.subTest(roles=roles), self.assertRaises(PipelineError):
                NativeRun(self.p, GRAPH).start(packet(active=roles), check)
        self.assertEqual(self.cli.writes, [])

    def test_replay_rewire_removal_or_changed_identity_cannot_mutate_graph(self):
        self.submit(GRAPH)
        before = self.cli.writes.copy()
        for graph, data in [(GRAPH, packet()), (dict(GRAPH, report=["count"]), packet(NEXT)),
                            ({"load": []}, packet(NEXT, ["load"])),
                            (GRAPH, dict(packet(NEXT), id=CID[:20] + "e" * 12))]:
            with self.subTest(graph=graph, tid=data["turn_id"]), self.assertRaises(PipelineError):
                NativeRun(self.p, graph).start(data, check)
        info = self.cli.pipelines[name(CID, "sum")]
        for changed in [dict(version="2"), dict(last_job_state="JOB_RUNNING"), dict(stopped=True),
                        dict(effective_spec_json="{}")]:
            with patch.dict(info, changed), self.assertRaises(PipelineError):
                NativeRun(self.p, GRAPH).start(packet(NEXT), check)
        with patch.dict(self.cli.repos[name(CID, "load")], auth_info={}), self.assertRaises(PipelineError):
            NativeRun(self.p, GRAPH).start(packet(NEXT), check)
        self.assertEqual(before, self.cli.writes)

    def test_unverified_parent_or_changed_worker_input_never_computes(self):
        run = NativeRun(self.p, GRAPH)
        run.start(packet(), check)
        compute = Mock()
        with self.assertRaises(PipelineError):
            run.step("sum", check, compute)
        run.step("load", check, lambda: node(TID, "load"))
        key = name(CID, "sum") + "@" + run.commit + ":/turn.json"
        changed = json.loads(self.cli.files[key])
        changed["outputs"]["load"]["text"] = "changed"
        self.cli.files[key] = chat_adapter.encode(changed)
        with self.assertRaisesRegex(PipelineError, "inputs changed"):
            run.step("sum", check, compute)
        compute.assert_not_called()

    def test_changed_revision_during_run_and_corrupt_output(self):
        first = NativeRun(self.p, GRAPH)
        first.start(packet(), check)
        compute = Mock(return_value=node(TID, "load"))
        with patch.dict(self.cli.pipelines[name(CID, "load")], version="2"), self.assertRaises(PipelineError):
            first.step("load", check, compute)
        compute.assert_not_called()
        second = NativeRun(self.p, GRAPH)
        second.start(packet(NEXT), check)
        compute.return_value = node(NEXT, "load")
        self.cli.files[name(CID, "load") + "@" + second.commit + ":/output.txt"] = b"changed"
        for _ in range(2):
            with self.assertRaises(PipelineError):
                second.step("load", check, compute)
        compute.assert_called_once_with()
        self.assertFalse(second.nodes)
        with self.assertRaises(PipelineError):
            second.finish()

    def test_uncertain_publication_pins_commit_and_abort_targets_only_matching_jobs(self):
        run = NativeRun(self.p, GRAPH)
        self.cli.lost = ("finish", "commit")
        with self.assertRaisesRegex(PipelineError, "unconfirmed"):
            run.start(packet(), check)
        self.assertTrue(run.commit)
        compute = Mock()
        with self.assertRaises(PipelineError):
            run.step("load", check, compute)
        compute.assert_not_called()
        pending = name(CID, "count") + "@" + run.commit
        self.cli.jobs[pending].update(state="JOB_RUNNING", finished=None)
        other = name(CID, "sum") + "@" + run.commit
        self.cli.jobs[other].update(state="JOB_RUNNING", finished=None, pipeline_version="2")
        run.abort()
        self.assertEqual(self.cli.stopped, [pending])
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)
