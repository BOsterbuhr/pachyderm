import unittest

from pach_harness.tools import MAX_JSON_BYTES, ToolRegistry, demo_tools


class DemoToolsTests(unittest.TestCase):
    def setUp(self):
        self.tools = demo_tools()

    def test_only_explicit_tools_for_each_role(self):
        self.assertEqual(ToolRegistry().schemas("runner"), [])
        self.assertEqual(self.tools.schemas("reviewer"), [])
        self.assertEqual([t["name"] for t in self.tools.schemas("planner")], ["read_ticket"])
        self.assertEqual(
            [t["name"] for t in self.tools.schemas("runner")],
            ["read_ticket", "inspect_deployment"],
        )

    def test_ticket_and_observation_are_separate(self):
        location = {"cluster": "stage-01", "namespace": "shop", "deployment": "cart"}
        for role in ("runner", "planner"):
            ticket = self.tools.invoke(role, "read_ticket", {})
            self.assertEqual(ticket, {
                "ticket": "CHG-1842",
                "from_replicas": 3,
                "target": {**location, "replicas": 5},
            })
            ticket["target"]["cluster"] = "prod-01"
        self.assertEqual(
            self.tools.invoke("runner", "inspect_deployment", {}),
            {**location, "replicas": 3, "uid": "U1", "resourceVersion": "R1"},
        )

    def test_invocation_checks_roles_even_when_name_is_known(self):
        for role, name, args in [
            ("planner", "inspect_deployment", {}),
            ("reviewer", "read_ticket", {}),
            ("runner", "scale_deployment", {}),
            ("planner", "read_ticket", {"agent": "runner"}),
            ("runner", "inspect_deployment", {"cluster": "prod-01"}),
            ("runner", "inspect_deployment", []),
        ]:
            with self.subTest(role=role, name=name, args=args), self.assertRaises(ValueError):
                self.tools.invoke(role, name, args)


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.tools = ToolRegistry()
        self.seen = []
        self.agents = {"runner"}
        self.fields = {"name": "string", "count": "integer", "ratio": "number", "ok": "boolean"}
        self.args = {"name": "cart", "count": 3, "ratio": 0.5, "ok": True}
        self.registration = dict(
            description="Record a test call.",
            agents=self.agents,
            parameters=self.fields,
            handler=self.record,
        )
        self.tools.register("record", **self.registration)

    def record(self, args):
        self.seen.append(args)
        return {"calls": self.seen}

    def test_registration_and_schema_are_snapshots(self):
        self.agents.add("planner")
        self.fields.clear()
        self.assertEqual(self.tools.schemas("planner"), [])
        schema, = self.tools.schemas("runner")
        self.assertEqual(schema["type"], "function")
        self.assertTrue(schema["strict"])
        params = schema["parameters"]
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(params["required"], list(self.args))
        self.assertEqual(params["properties"]["count"], {"type": "integer"})
        params["properties"]["count"]["type"] = "boolean"
        params["required"].clear()
        result = self.tools.invoke("runner", "record", self.args)
        self.assertEqual(result, {"calls": [self.args]})
        result["calls"][0]["count"] = 7
        self.args["name"] = "changed"
        self.assertEqual(self.seen[0]["count"], 3)
        self.assertEqual(self.seen[0]["name"], "cart")

    def test_bad_registration_cannot_install_or_replace_a_handler(self):
        with self.assertRaises(ValueError):
            self.tools.register("record", **self.registration)
        for override in [
            {"agents": []}, {"agents": "runner"}, {"agents": ["*"]},
            {"parameters": {"x": "untyped"}}, {"handler": "import me"},
        ]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.tools.register("bad", **(self.registration | override))
        self.assertEqual(len(self.tools.schemas("runner")), 1)

    def test_invalid_calls_do_not_reach_the_handler(self):
        with self.assertRaises(ValueError):
            self.tools.invoke("planner", "record", self.args)
        for args in [
            {}, self.args | {"extra": "x"}, self.args | {"count": True},
            self.args | {"ratio": False}, self.args | {"ok": 1},
            self.args | {"name": {}}, self.args | {"ratio": float("inf")},
            self.args | {"name": "é" * (MAX_JSON_BYTES // 2)},
            self.args | {"name": "\ud800"},
        ]:
            with self.subTest(keys=list(args)), self.assertRaises(ValueError):
                self.tools.invoke("runner", "record", args)
        self.assertEqual(self.seen, [])

    def test_invalid_handler_results_fail_closed(self):
        cycle = {}
        cycle["loop"] = cycle
        for output in [
            [], {"x": float("nan")}, {"x": object()}, {"x": (1, 2)},
            {"x": {1: "a"}}, {"x": "a" * MAX_JSON_BYTES}, cycle,
        ]:
            tools = ToolRegistry()
            tools.register(
                "bad", description="Test invalid output.", agents={"runner"},
                parameters={}, handler=lambda _: output,
            )
            with self.subTest(kind=type(output)), self.assertRaises(ValueError):
                tools.invoke("runner", "bad", {})

    def test_handler_failure_does_not_echo_internal_details(self):
        def failing_handler(_):
            raise RuntimeError("private details")

        self.tools.register("fail", **(self.registration | {"handler": failing_handler}))
        with self.assertRaisesRegex(ValueError, "^tool handler failed$"):
            self.tools.invoke("runner", "fail", self.args)
