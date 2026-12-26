import json
import unittest
from unittest.mock import patch

from pach_harness.tree import AgentTree, Store
from pach_harness.tree_fixture import GOAL, TreeFixture
from pach_harness.tree_provider import TreeModel


class Trees(unittest.TestCase):
    def setUp(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        self.t = AgentTree.create(s, GOAL, "case")

    def call(self, tool, **kwargs):
        version, context = self.t.context()
        self.assertIsNotNone(context)
        return self.t.apply(version, {"tool": tool, "args": kwargs, "reason": "Public purpose"})

    def test_six_agent_fixture(self):
        out = self.t.run(TreeFixture())
        self.assertEqual((len(out["agents"]), len(out["events"])), (6, 22))
        self.assertEqual({a["status"] for a in out["agents"]}, {"completed"})
        self.assertIn("HOLD", out["agents"][0]["result"])
        self.assertEqual(out["jobs"][0]["input_commit"], out["artifacts"][0]["id"])
        self.assertIn(out["artifacts"][0]["digest"], out["artifacts"][1]["content"])
        self.assertEqual(out, self.t.run(TreeFixture()))

    def test_pfs_pps_and_sibling_denial(self):
        self.call("spawn_agent", name="A", task="Read source")
        commit = self.call("pfs_put", path="/in.md", content="notes")["commit"]
        self.call("spawn_agent", name="B", task="Other source")
        self.call("list_agents")
        self.assertEqual(self.t.context()[1]["agent"]["name"], "B")
        with self.assertRaises(ValueError):
            self.call("pfs_get", commit=commit)
        with self.assertRaises(ValueError):
            self.call("cancel_agent", id="a2")
        self.call("complete", result="B done")
        self.assertEqual(self.call("pfs_get", commit=commit)["content"], "notes")
        with self.assertRaises(ValueError):
            self.call("pps_run", pipeline="unapproved", commit=commit)
        self.call("complete", result="A done")
        self.assertEqual(self.call("pfs_get", commit=commit)["content"], "notes")

    def test_child_failure_cannot_be_claimed_as_success(self):
        self.call("spawn_agent", name="Reviewer", task="Review input")
        self.t.fail(self.t.context()[0])
        self.call("complete", result="PASS")
        agent = self.t.snapshot()["agents"][0]
        self.assertEqual(agent["status"], "incomplete")
        self.assertNotIn("PASS", agent["result"])
        self.assertIn("Reviewer", agent["result"])

    def test_subtree_cancel(self):
        self.call("spawn_agent", name="A", task="Assess")
        self.call("spawn_agent", name="B", task="Read")
        self.call("list_agents")
        self.call("cancel_agent", id="a2")
        self.assertEqual([a["status"] for a in self.t.snapshot()["agents"][1:]],
                         ["cancelled", "cancelled"])

    def test_wait_for_grandchild(self):
        self.call("spawn_agent", name="A", task="Assess")
        self.call("spawn_agent", name="B", task="Read")
        self.call("list_agents")
        self.call("wait_agent", id="a3")
        self.call("wait_agent", id="a3")
        self.call("complete", result="Finding")
        self.assertEqual(self.t.context()[1]["wait_result"]["result"], "Finding")

    def test_escape_and_stale_turn(self):
        with self.assertRaises(ValueError):
            self.call("pfs_put", path="../wrong", content="data")
        self.call("list_agents")
        with self.assertRaises(RuntimeError):
            self.t.apply(0, {"tool": "list_agents", "args": {}, "reason": "stale"})
        self.assertEqual(len(self.t.snapshot()["events"]), 1)

    def test_concurrent_driver_skips_claimed_turn(self):
        outer = self
        class Driver:
            calls = 0

            def next_call(self, context):
                self.calls += 1
                outer.t.run(self)
                return {"tool": "complete", "args": {"result": "Finished"}, "reason": "Done"}
        d = Driver()
        self.assertEqual(len(self.t.run(d)["events"]), 1)
        self.assertEqual(d.calls, 1)

    def test_expired_turn_fenced(self):
        call = {"tool": "list_agents", "args": {}, "reason": "Test lease"}
        with self.t.store.claim(self.t.run_id, 0, duration=-1) as expired:
            with self.assertRaises(RuntimeError):
                self.t.apply(0, call, lease=expired)
            with self.t.store.claim(self.t.run_id, 0) as fresh:
                with self.assertRaises(RuntimeError):
                    self.t.apply(0, call, lease=expired)
                self.t.apply(0, call, lease=fresh)
        self.assertEqual(len(self.t.snapshot()["events"]), 1)

    def test_model_uses_client_contract(self):
        model = TreeModel("https://example.invalid/v1/chat/completions", "simulation")
        def response(body):
            context = json.loads(json.loads(body)["messages"][1]["content"])
            step = TreeFixture().next_call(context)
            return json.dumps({"choices": [{"message": {"content": json.dumps(step)}}]}).encode()
        with patch.object(model, "_post", side_effect=response) as mock:
            result = self.t.run(model)
            self.assertEqual(mock.call_count, 22)
            self.assertEqual(result["agents"][0]["status"], "completed")
