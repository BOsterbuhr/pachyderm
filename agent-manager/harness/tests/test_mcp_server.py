"""Check the actual MCP dispatcher, journal and background worker with no cluster."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import mcp_agents, mcp_server, mcp_tools
from pach_harness.chat_pps import PipelineError
from pach_harness.mcp_history import history


ROOTS = [dict(name=k, agent=k) for k in ("quality", "statistics")]
REPORT = dict(name="summary", agent="report", needs=["statistics", "quality"])
CALL = dict(conversation="demo", request_id="one", message="[1,2,3]", steps=[REPORT, *ROOTS])


class Native:
    def __init__(self, p, graph):
        self.p = p
        self.pins = {key: ("1", "a" * 32) for key in graph}
        self.commit = None

    def start(self, packet, check):
        self.p.start(packet)
        self.commit = uuid4().hex
        return self.commit

    def step(self, role, check, compute):
        node = compute()
        self.p.verify(role, node)
        return node

    def finish(self):
        self.p.finish()

    def abort(self):
        self.p.abort()


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())) / "private"
        self.journal = self.enterContext(history(self.directory, "pilot"))
        self.mirror = self.enterContext(patch.object(self.journal, "mirror"))
        self.enterContext(patch.object(mcp_server, "NativeRun", Native))
        self.agent = self.enterContext(patch.object(mcp_agents, "invoke", side_effect=self.compute))
        self.pipe = Mock()
        self.executor = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.host = mcp_server.Host(self.directory, self.pipe, self.journal, self.executor)

    @staticmethod
    def compute(root, attempt, agent, message, inputs):
        return dict(text=agent + " " + message, sandbox=dict(attempt_id=attempt, deleted=True))

    def submit(self, **changes):
        return self.host.call_tool(mcp_tools.RUN, CALL | changes)

    def status(self, request="one", **options):
        return self.host.call_tool(mcp_tools.STATUS, dict(conversation="demo", request_id=request,
                                                        wait_seconds=3, **options))

    def test_fan_in_replay_grow_and_verify_history(self):
        first = self.submit()
        done = self.status()
        self.assertEqual((first["status"], done["status"]), ("queued", "completed"))
        self.assertEqual(set(self.agent.call_args.args[-1]), {"statistics", "quality"})
        self.assertEqual(done["nodes"]["summary"]["text"], "report [1,2,3]")
        self.assertNotIn("text", done["nodes"]["quality"])
        self.assertEqual(self.status(step="quality")["nodes"]["quality"]["text"], "quality [1,2,3]")
        self.assertTrue(self.submit()["replayed"])
        self.assertIn("error", self.submit(message="changed"))
        self.assertEqual(self.agent.call_count, 3)
        self.assertIn("error", self.submit(request_id="other", steps=[dict(REPORT, needs=[])]))
        self.submit(request_id="two", steps=[dict(name="last", agent="report", needs=["summary"])])
        second = self.status("two")
        self.assertEqual(second["input_repo"], done["input_repo"])
        self.assertNotEqual(second["commit"], done["commit"])
        self.assertEqual(second["nodes"]["summary"]["pipeline"], done["nodes"]["summary"]["pipeline"])
        self.assertTrue(all(n["verified"] for n in second["nodes"].values()))
        self.assertEqual(self.agent.call_count, 7)
        self.assertEqual(self.status()["commit"], done["commit"])
        page = self.host.call_tool(mcp_tools.DAG, {"conversation": "demo"})
        self.assertEqual(page["graph"]["last"]["needs"], ["summary"])
        self.assertEqual(self.pipe.start.call_count, 2)
        self.assertEqual(self.pipe.finish.call_count, 2)

    def test_three_ids_never_alias_a_node_or_close_a_cycle(self):
        for bad in ("in", "input", "not-valid", "X", "a" * 17):
            self.assertIn("error", self.submit(steps=[dict(name=bad, agent="record")]))
        self.submit()
        self.assertEqual(self.status()["status"], "completed")
        page = self.host.call_tool(mcp_tools.DAG, {"conversation": "demo"})
        seen = set()

        def visit(node):
            self.assertNotIn(node["id"], seen)
            self.assertLessEqual(set(node["parents"]), seen)
            seen.add(node["id"])

        for event in page["events"]:
            for node in event.get("nodes", []):
                visit(node)
            visit(event)
            if "input" in event:
                visit(event["input"])
        self.assertEqual(len([k for k in seen if not k.startswith("event:")]), 4)

    def test_reject_bad_graph_extra_fields_and_unknown_tools_without_storing_untrusted_payload(self):
        for changes in (dict(steps=[]), dict(steps=[REPORT]), dict(steps=ROOTS * 2),
                        dict(steps=[dict(name="x", agent="other")]),
                        dict(steps=[dict(name="x", agent="record", needs=["x"])]),
                        dict(steps=[dict(name="x", agent="record", needs=[{}])]),
                        dict(steps=[dict(name="x", agent="record", image="private-data")]),
                        dict(project="private-data"), dict(request_id="a/b"), dict(message="")):
            self.assertIn("error", self.submit(**changes))
        denied = self.host.call_tool("private-data", dict(conversation="demo"))
        self.assertIn("error", denied)
        self.assertNotIn("private-data", str(self.mirror.call_args_list))
        self.pipe.start.assert_not_called()
        self.agent.assert_not_called()
        page = self.host.call_tool(mcp_tools.DAG, {"conversation": "demo"})
        self.assertTrue(page["before"])
        older = self.host.call_tool(mcp_tools.DAG, dict(conversation="demo", before=page["before"]))
        self.assertEqual(len(older["events"]), 1)
        self.assertEqual(older["events"][0]["status"], "rejected")

    def test_failed_agent_skips_only_dependents_and_failure_is_durable(self):
        def compute(*args):
            if args[2] == "quality":
                raise mcp_agents.AgentError("Synthetic failure")
            return self.compute(*args)
        self.agent.side_effect = compute
        self.submit()
        failed = self.status()
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["nodes"]["summary"]["status"], "skipped")
        self.assertTrue(failed["nodes"]["statistics"]["verified"])
        self.assertEqual(self.status(step="quality")["nodes"]["quality"]["text"], "Synthetic failure")
        self.assertTrue(self.submit()["replayed"])
        self.assertEqual(self.agent.call_count, 2)

    def test_unverified_job_blocks_downstream_and_does_not_leak_implementation_errors(self):
        self.pipe.verify.side_effect = RuntimeError("private-data")
        self.submit()
        result = self.status()
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("private-data", str(result))
        self.assertEqual(self.agent.call_count, 1)
        self.pipe.abort.assert_called_once()
        self.assertFalse(any(n["verified"] for n in result["nodes"].values()))

    def test_stable_id_during_execution_and_conversation_isolation(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.pipe.start.side_effect = lambda _: gate.wait(3)
        first = self.submit()
        self.assertTrue(self.submit()["replayed"])
        self.assertIn("error", self.submit(request_id="two"))
        self.assertIn("error", self.host.call_tool(mcp_tools.STATUS, dict(conversation="other", request_id="one")))
        gate.set()
        self.assertEqual(self.status()["turn_id"], first["turn_id"])
        other = self.host.call_tool("pachyderm_statistics", dict(conversation="other", request_id="one", message="3"))
        self.assertNotEqual(other["input_repo"], first["input_repo"])
        self.assertEqual(self.host.call_tool(mcp_tools.STATUS, dict(conversation="other", request_id="one",
                                                                  wait_seconds=3))["status"], "completed")

    def test_lost_client_reopen_preserves_receipt_and_marks_interrupted_without_resubmission(self):
        # Simulate a crash immediately after the admission transaction.
        directory = self.directory / "lost"
        with history(directory, "pilot") as journal:
            with self.assertRaises(BlockingIOError), history(directory, "pilot"):
                pass
            with patch.object(journal, "mirror"):
                host = mcp_server.Host(directory, self.pipe, journal, Mock())
                first = host.call_tool(mcp_tools.RUN, CALL)
        with self.assertRaises(PermissionError), history(directory, "other-pilot"):
            pass
        with history(directory, "pilot") as journal, patch.object(journal, "mirror"):
            host = mcp_server.Host(directory, self.pipe, journal, self.executor)
            replay = host.call_tool(mcp_tools.RUN, CALL)
            self.assertEqual(replay["turn_id"], first["turn_id"])
            self.assertEqual(replay["status"], "interrupted")
            self.pipe.start.assert_not_called()

    def test_reconcile_exactly_eight_unsent_audit_records(self):
        self.mirror.side_effect = PipelineError("unavailable")
        for _ in range(7):
            self.assertTrue(self.host.call_tool("invalid", {"conversation": "demo"})["audit_pending"])
        self.mirror.side_effect = None
        self.assertNotIn("audit_pending", self.host.call_tool("invalid", {"conversation": "demo"}))
        self.assertIsNone(self.journal.pending())
        self.assertEqual(json.loads(self.mirror.call_args.args[-1])["id"], "event:8")

    def test_foreign_audit_repository_is_never_written(self):
        from pach_harness.mcp_history import History
        from pach_harness.chat_pps import _repo
        item = dict(repo=_repo(self.journal.repo), description="Pachyderm MCP audit " + self.journal.identity,
                    auth_info={"roles": ["repoOwner"]})
        for bad in [dict(item, description="other"), dict(item, auth_info={"roles": ["repoReader"]}),
                    dict(item, auth_info={"roles": "repoOwner"})]:
            self.pipe._call.reset_mock()
            self.pipe._call.return_value = json.dumps(bad).encode()
            with self.assertRaises(PipelineError):
                History.mirror(self.journal, self.pipe, 2, b"event")
            self.pipe._call.assert_called_once_with("list", "repo", "--raw")
        self.pipe._call.side_effect = [json.dumps(item).encode(), b"", b"corrupt"]
        with self.assertRaises(PipelineError):
            History.mirror(self.journal, self.pipe, 2, b"event")

    def test_omitted_steps_reuse_last_active_plan_and_model_receipt(self):
        with patch.object(mcp_server.mcp_llm, "invoke", return_value=dict(
                text="Model output", model="local", sandbox={"deleted": True})) as invoke:
            self.host.call_tool("pachyderm_planner", dict(conversation="demo", request_id="one", message="Plan"))
            previous = self.status()
            self.host.call_tool(mcp_tools.RUN, dict(conversation="demo", request_id="two", message="Update"))
            latest = self.status("two")
            self.assertEqual(invoke.call_count, 2)
            self.assertEqual(latest["nodes"]["planner"]["model"], "local")
            self.assertEqual(previous["nodes"]["planner"]["pipeline"], latest["nodes"]["planner"]["pipeline"])
            self.assertNotEqual(previous["commit"], latest["commit"])
            self.assertEqual(latest["nodes"]["planner"]["pipeline_version"], "1")
            self.assertEqual(latest["nodes"]["planner"]["spec_commit"], "a" * 32)
