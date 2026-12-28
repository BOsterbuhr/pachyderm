"""Graph tools use public state and never submit a turn or disclose prompt or output text."""
from copy import deepcopy
import json
import unittest

from pach_harness import platform_graph as graph, platform_model as model
from pach_harness.platform_service import public
from test_platform_model import step


FLOW = [step("join", "report", "left", "right"), step("left", "profile", "start"),
        step("right", "analyst", "start", condition="contains", match="private literal"),
        step("start", "record")]


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.state = model.seed()
        for agent in self.state["agents"]:
            self.deploy(agent)
        self.language = model.agent(self.state, "analyst", 1)
        self.language.update(approval=True, instructions="private instructions", budget=149)
        self.state.update(project="analytics", console="https://example.org/manager/",
                          broker=dict(online=True), models=[dict(id="builtin", available=True),
                                                          dict(id=self.language["model"], available=False)])

    def deploy(self, agent):
        pipeline = f'agent-{agent["name"]}-v{agent["revision"]}'
        agent.update(status="deployed", pin=dict(pipeline=pipeline, version="1", spec_commit="b" * 32,
                                                 other="private pin metadata"))

    def call(self, action, **args):
        return model.apply(self.state, model.CLIENT, action, args)

    def submit(self, request="a", conversation="test", **args):
        return self.call("run", conversation=conversation, request_id=request, message="private input", **args)

    def view(self, fn, **args):
        snapshot = public(self.state)
        before = deepcopy(snapshot)
        try:
            result = fn(snapshot, dict(conversation="test", **args))
        finally:
            self.assertEqual(snapshot, before)
        payload = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("private", payload)
        self.assertLess(len(payload.encode()), 32 * 1024 - 64)
        return result

    def test_preview_matches_admission_for_inline_saved_and_inherited_graph(self):
        self.call("workflow", name="flow", steps=FLOW)
        for options in (dict(steps=FLOW), dict(workflow="flow")):
            plan = self.view(graph.preview, **options)
            self.assertEqual(plan["levels"], [["start"], ["left", "right"], ["join"]])
            self.assertTrue(plan["preview"])
            self.assertNotIn("id", plan)
            self.assertEqual(plan["max_output_tokens"], 149)
            self.assertEqual(plan["nodes"]["left"]["max_output_tokens"], 0)
            self.assertTrue(plan["nodes"]["right"]["approval"])
            self.assertFalse(plan["nodes"]["right"]["model_available"])
            self.assertEqual(plan["nodes"]["right"]["condition"], "contains")
        self.assertEqual(plan["workflow"], "flow")
        run = self.submit(workflow="flow")
        for name, summary in plan["nodes"].items():
            for key in ("agent", "revision", "pipeline", "needs", "condition", "approval"):
                self.assertEqual(summary[key], run["nodes"][name][key])
        other = self.submit("other", conversation="other", steps=[step("other")])
        fresh = model.apply(self.state, model.HUMAN, "create_agent", dict(name="analyst", kind="analyst", budget=320))
        self.deploy(fresh)
        self.assertNotEqual(run["id"], other["id"])
        inherited = self.view(graph.preview)
        self.assertEqual(inherited["graph_from"], run["id"])
        self.assertEqual(inherited["max_output_tokens"], 320)
        self.assertEqual(inherited["nodes"]["right"]["revision"], 2)
        self.assertEqual(self.view(graph.dag)["nodes"]["right"]["revision"], 1)
        self.assertEqual(self.submit("b")["nodes"]["right"]["revision"], 2)

    def test_preview_rejects_invalid_graph_and_stale_delegation(self):
        for args in ({}, dict(workflow="unknown"), dict(steps=FLOW, workflow="flow"),
                     dict(steps=[step("loop", "record", "loop")]), dict(steps=[step("x", "missing")]),
                     dict(steps=[step("start", "record", condition="failure")]), dict(message="private")):
            with self.subTest(args=args), self.assertRaises(model.Rejected):
                self.view(graph.preview, **args)
        self.call("workflow", name="flow", steps=FLOW)
        model.agent(self.state, "record", 1)["delegates"] = ["profile"]
        with self.assertRaisesRegex(model.Rejected, "Delegation denied"):
            self.view(graph.preview, workflow="flow")

    def test_wait_reasons_and_conditions_use_snapshot(self):
        run = self.submit(steps=FLOW)
        self.state["broker"]["online"] = False
        nodes = self.view(graph.dag)["nodes"]
        self.assertEqual(nodes["start"]["wait_reason"], "worker_offline")
        self.assertEqual(nodes["join"]["wait_reason"], "dependencies")
        self.assertEqual(nodes["join"]["blocked_by"], ["left", "right"])
        self.state["broker"]["online"] = True
        run["nodes"]["start"].update(status="completed", verified=True, text="private literal")
        model.advance(self.state, run)
        nodes = self.view(graph.dag)["nodes"]
        self.assertEqual(nodes["right"]["wait_reason"], "human_approval")
        model.apply(self.state, model.HUMAN, "approve", dict(id=run["id"], step="right"))
        self.assertEqual(self.view(graph.dag)["nodes"]["right"]["wait_reason"], "model_unavailable")
        self.call("pause", id=run["id"])
        self.assertEqual(self.view(graph.dag)["nodes"]["left"]["wait_reason"], "paused")

    def test_focus_and_retry_expose_only_verified_successes(self):
        run = self.submit(steps=FLOW)
        run["nodes"] = dict(reversed(list(run["nodes"].items())))
        for node in run["nodes"].values():
            node.update(status="completed", verified=True, text="private output", commit="a" * 32,
                        output_sha256="d" * 64, attempt_id="e" * 32)
        run.update(status="completed")
        retry = self.call("retry", id=run["id"], step="right", request_id="retry")
        result = self.view(graph.dag, step="left")
        self.assertEqual(result["id"], retry["id"])
        self.assertEqual(result["retry_of"], run["id"])
        self.assertEqual(result["nodes"]["left"]["reused_from"], run["id"])
        self.assertEqual(result["nodes"]["start"]["commit"], "a" * 32)
        self.assertEqual(result["nodes"]["start"]["spec_commit"], "b" * 32)
        self.assertEqual(result["levels"], [["start"], ["left"]])
        self.assertEqual(result["console"], "https://example.org/manager/#runs/" + retry["id"] + "/left")
        self.assertEqual(result["project"], "analytics")
        run["nodes"]["left"].update(status="failed", error="private failure")
        run["nodes"]["right"].update(verified=False)
        prior = self.view(graph.dag, id=run["id"])
        for name in ("right", "left"):
            self.assertNotIn("commit", prior["nodes"][name])
            self.assertNotIn("output_sha256", prior["nodes"][name])

    def test_wrong_conversation_missing_step_and_legacy_manager(self):
        other = self.submit(conversation="other", steps=FLOW)
        self.submit(steps=FLOW)
        for invalid in (dict(id=other["id"]), dict(step="missing"), dict(id="invalid"), dict(agent="x")):
            with self.subTest(args=invalid), self.assertRaises(model.Rejected):
                self.view(graph.dag, **invalid)
        for key in ("console", "project", "broker", "models"):
            del self.state[key]
        result = self.view(graph.dag)
        self.assertNotIn("project", result)
        self.assertNotIn("console", result)
        self.assertIsNone(result["nodes"]["start"]["model_available"])
        self.assertIsNone(self.view(graph.preview)["worker_online"])

    def test_maximum_graph_fits_in_one_response(self):
        names = ["step" + str(i).zfill(20) for i in range(12)]
        steps = [step(name, "analyst", *names[max(0, i - 4):i]) for i, name in enumerate(names)]
        self.assertEqual(self.view(graph.preview, steps=steps)["max_output_tokens"], 149 * 12)
        self.submit(steps=steps)
        self.assertEqual(self.view(graph.dag, step=names[-1])["levels"], [[name] for name in names])
