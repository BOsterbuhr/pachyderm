import json
from pathlib import Path
import subprocess
import sys
import unittest

from pach_harness.catalog import catalog, validate_call
from pach_harness.journal import Journal
from pach_harness.tree import AgentTree, Store, TOOLS
from pach_harness.tree_fixture import GOAL, TreeFixture


def call(name, /, **args):
    return {"tool": name, "args": args, "reason": "Check the synthetic review."}


class CatalogTests(unittest.TestCase):
    def export(self, *flags):
        output = subprocess.run(
            [sys.executable, "-B", "-S", "-W", "error", "-m", "pach_harness.catalog", *flags],
            cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True)
        self.assertEqual(output.stderr, b"")
        return json.loads(output.stdout)

    def test_offline_module_exports_every_closed_input(self):
        document = self.export()
        self.assertEqual(document, catalog())
        self.assertEqual(document["version"], "pach_harness.tree.v1")
        self.assertEqual([t["name"] for t in document["tools"]], list(TOOLS))
        for tool in document["tools"]:
            name = tool["name"]
            schema = tool["inputSchema"]
            args = schema["properties"]["args"]
            for obj, keys in [(schema, {"args", "reason"}), (args, set(TOOLS[name]))]:
                self.assertEqual(obj["type"], "object")
                self.assertIs(obj["additionalProperties"], False)
                self.assertEqual(set(obj["required"]), keys)
                self.assertEqual(obj["properties"].keys(), keys)
            self.assertEqual(schema["properties"]["reason"]["maxLength"], 240)
            for field in args["properties"].values():
                self.assertEqual(field["type"], "string")
            request = call(name, **TOOLS[name])
            self.assertEqual(validate_call(request, TOOLS), request)

    def test_live_schemas_are_offline_and_use_native_handles(self):
        document = self.export("--live")
        self.assertEqual(document, catalog(TOOLS, live=True))
        args = {t["name"]: t["inputSchema"]["properties"]["args"]["properties"]
                for t in document["tools"]}
        self.assertEqual(args["pfs_put"]["path"]["enum"], ["/report.md"])
        for name, key in [("pfs_get", "commit"), ("pps_run", "commit"), ("pps_inspect", "job")]:
            self.assertEqual(args[name][key]["pattern"], "^[a-f0-9]{32}$")
            request = call(name, **{**TOOLS[name], key: "0123abcd" * 4})
            self.assertEqual(validate_call(request, TOOLS, live=True), request)
            with self.assertRaises(ValueError):
                validate_call(request, TOOLS)
            for bad in (TOOLS[name][key], "f" * 31, "0" * 33, "A" * 32, "g" * 32):
                request["args"][key] = bad
                with self.subTest(tool=name, value=bad), self.assertRaises(ValueError):
                    validate_call(request, TOOLS, live=True)
        request = call("pfs_put", path="/report.md", content="ok")
        self.assertEqual(validate_call(request, TOOLS, live=True), request)
        for path in ("report.md", "/other.md", "/nested/report.md"):
            request["args"]["path"] = path
            self.assertEqual(validate_call(request, TOOLS), request)
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_call(request, TOOLS, live=True)

    def test_scope_is_explicit_and_detached(self):
        scope = {"pps_run": {"commit": "private", "pipeline": "other"}}
        document = catalog(scope)
        self.assertNotIn("private", json.dumps(document))
        tool, = document["tools"]
        self.assertEqual(tool["name"], "pps_run")
        fields = tool["inputSchema"]["properties"]["args"]["properties"]
        self.assertEqual(fields["pipeline"]["enum"], ["review-notes"])
        fields["pipeline"]["enum"].append("other")
        self.assertNotEqual(catalog(scope), document)
        self.assertEqual(catalog({})["tools"], [])
        for scope in [None, ["list_agents"], {"exec": {}}, {"spawn_agent": {"task": ""}}]:
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                catalog(scope)
        with self.assertRaises(ValueError):
            validate_call(call("list_agents"), {})

    def test_rejects_host_fields_and_invalid_arguments(self):
        request = call("list_agents")
        for field in ("tenant", "run_id", "actor", "call_id", "delivery_id", "lease"):
            for bad in [{**request, field: "fake"}, call("list_agents", **{field: "fake"})]:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    validate_call(bad, TOOLS)
        for bad in [
            {}, {"tool": "list_agents", "args": {}}, call("unknown"),
            {**request, "args": []}, {**request, "tool": []},
            *({**request, "reason": v} for v in (" ", "a\nb", "x" * 241, None)),
            call("spawn_agent", name="A"), call("spawn_agent", name="x" * 49, task="ok"),
            call("spawn_agent", name="A\nB", task="ok"), call("wait_agent", id=True),
            call("pps_run", pipeline="other", commit="c1"), call("pfs_get", commit="j1"),
            call("pps_inspect", job="j0"), call("complete", result="x" * 2049),
            call("pfs_put", path="../escape", content="ok"),
            call("pfs_put", path="a" * 81, content="ok"),
            call("pfs_put", path="/ok", content="a" * 8193),
        ]:
            with self.subTest(tool=bad.get("tool")), self.assertRaises(ValueError):
                validate_call(bad, TOOLS)

    def test_fixture_uses_only_available_schemas(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        tree = AgentTree.create(store, GOAL, "case")
        fixture = TreeFixture()
        restricted = False
        while True:
            version, context = tree.context()
            if context is None:
                break
            available = context["tools"]
            self.assertEqual({t["name"] for t in catalog(available)["tools"]}, set(available))
            if "complete" not in available:
                restricted = True
                with self.assertRaises(ValueError):
                    validate_call(call("complete", result="premature"), available)
            tree.apply(version, validate_call(fixture.next_call(context), available))
        self.assertTrue(restricted)
        self.assertEqual(len(tree.snapshot()["events"]), 22)

    def test_lost_spawn_reply_reuses_host_receipt(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        journal = Journal(":memory:")
        self.addCleanup(journal.close)
        tree = AgentTree.create(store, GOAL, "retry")
        version, context = tree.context()
        request = validate_call(call("spawn_agent", name="A", task="Review"), context["tools"])
        key = ("tenant", tree.run_id, context["agent"]["id"], "turn-1", request["tool"])
        journal.invoke(*key, request["args"], lambda: tree.apply(version, request))
        receipt = journal.invoke(*key, request["args"], self.fail)
        self.assertEqual(receipt, {"id": "a2"})
        self.assertEqual(len(tree.snapshot()["agents"]), 2)
        self.assertEqual(len({e["delivery_id"] for e in journal.events(*key[:2])}), 2)
