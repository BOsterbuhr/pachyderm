"""Exercise the Manager protocol offline against its real policy and stdio framing."""
from argparse import Namespace
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import platform_client as client, platform_model as model
from pach_harness.mcp_adapter import serve_tools
from pach_harness.platform_service import public
from test_mcp_adapter import HELLO, READY, lines, rpc


STEPS = [dict(name="source", agent="record"), dict(name="summary", agent="report", needs=["source"])]
TASK = dict(conversation="chat", request_id="message-1", message="Synthetic input", steps=STEPS)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.state = model.seed()
        for a in self.state["agents"]:
            a.update(status="deployed", pin=dict(pipeline="agent-" + a["name"] + "-v1", version="1"))
        self.audit = []
        self.host = client.Host(Mock(side_effect=self.request))

    def request(self, path, body):
        if path == "/audit":
            self.audit.append(body)
            return {}
        self.assertEqual(path, "/api")
        self.assertEqual(body.keys(), {"action", "args"})
        try:
            reply = public(model.apply(self.state, model.CLIENT, **body))
        except model.Rejected as exc:
            return {"error": str(exc)}
        if body["action"] == "state":
            reply.update(broker={"online": True}, models=[])
        return reply

    def invoke(self, action, **args):
        reply = self.host.call_tool("pachyderm_" + action, args)
        self.assertNotIn("error", reply)
        self.assertLessEqual(client._size(reply), client._MAX)
        return reply

    def test_discovery_instructions_and_robot_boundary(self):
        stream = BytesIO(lines(HELLO, READY, rpc(1, "tools/list"),
                               rpc(2, "tools/call", name="pachyderm_run", arguments=TASK)))
        sink = BytesIO()
        serve_tools(self.host, stream, sink)
        hello, tools, run = [json.loads(line)["result"] for line in sink.getvalue().splitlines()]
        self.assertIn("pachyderm_inspect", hello["instructions"])
        self.assertNotIn("pachyderm_status", hello["instructions"])
        self.assertEqual(run["structuredContent"]["status"], "queued")
        self.assertFalse(run["isError"])
        self.assertTrue(all(not t["inputSchema"]["additionalProperties"] for t in tools["tools"]))
        self.assertIn("pachyderm_workflow", [t["name"] for t in tools["tools"]])
        self.host.request.reset_mock()
        for name in ("approve", "deny", "retire_agent", "suspend_agent", "claim", "complete", "unknown"):
            self.assertIn("error", self.host.call_tool("pachyderm_" + name, {}))
        for args in [dict(TASK, actor=model.HUMAN), dict(TASK, steps=[dict(STEPS[0], cmd=["private"])]),
                     dict(TASK, steps=[dict(STEPS[0], needs=["x", "x"])]), dict(TASK, message="x" * 4001)]:
            self.assertIn("error", self.host.call_tool("pachyderm_run", args))
        self.assertEqual(len(self.host.request.call_args_list), 11)
        self.assertTrue(all(c.args[0] == "/audit" for c in self.host.request.call_args_list))
        self.assertEqual(self.audit[1:8], [dict(tool="unknown", outcome="error", run_id=None)] * 7)
        self.assertEqual(self.audit[8:], [dict(tool="pachyderm_run", outcome="error", run_id=None)] * 4)

    def test_agent_workflow_memory_and_control(self):
        self.assertTrue(self.invoke("state")["broker"]["online"])
        agent = self.invoke("create_agent", name="reader", kind="analyst", instructions="Read carefully.",
                            delegates=["report"], approval=True, budget=128)
        self.assertEqual(agent["owner"], model.CLIENT)
        pending = self.invoke("deploy_agent", name="reader", revision=agent["revision"])
        self.assertEqual(self.invoke("list_agents", name="reader")["agents"], [pending])
        self.invoke("memory", conversation="chat", key="format", value="JSON")
        self.invoke("memory", conversation="other", key="format", value="Markdown")
        self.assertEqual([m["value"] for m in self.invoke("list_memory", conversation="chat")["memory"]], ["JSON"])
        workflow = self.invoke("workflow", name="flow", steps=STEPS)
        self.assertEqual(self.invoke("list_workflows")["workflows"], [workflow])
        args = dict(conversation="chat", request_id="msg", workflow="flow", message="Example")
        run = self.invoke("run", **args)
        self.assertEqual(run, self.invoke("run", **args))
        self.assertIn("error", self.host.call_tool("pachyderm_run", dict(args, message="Changed")))
        self.assertEqual(self.invoke("pause", id=run["id"])["status"], "paused")
        self.assertEqual(self.invoke("resume", id=run["id"])["status"], "queued")
        self.assertEqual(self.invoke("cancel", id=run["id"])["status"], "cancelled")
        new = self.invoke("retry", id=run["id"], request_id="retry")
        self.assertEqual(new["retry_of"], run["id"])
        self.assertEqual(len(self.invoke("impact", name="record", revision=1)["runs"]), 2)
        self.assertEqual(len(self.invoke("history", conversation="chat")["runs"]), 2)
        events = self.invoke("history", kind="events", id=run["id"])["events"]
        self.assertTrue(events and all(row["run_id"] == run["id"] for row in events))

    def test_verified_outputs_evaluations_retries_and_compare(self):
        run = self.invoke("run", **TASK)
        current = self.state["runs"][0]
        current["nodes"]["source"].update(status="completed", verified=True, text="Example verified")
        current["nodes"]["summary"].update(status="failed", text="Unverified")
        current.update(status="failed", error="Failure")
        details = self.invoke("inspect", id=run["id"], wait_seconds=10)
        self.assertEqual(details["failure"], "Failure")
        self.assertNotIn("text", details["nodes"]["source"])
        outputs = self.invoke("outputs", id=run["id"])["outputs"]
        self.assertEqual([r["text"] for r in outputs], ["Example verified"])
        self.assertEqual(self.invoke("outputs", id=run["id"], step="summary")["outputs"], [])
        result = self.invoke("evaluate", run_id=run["id"], step="source", expected="verified")
        self.assertTrue(result["passed"])
        self.assertEqual(self.invoke("history", id=run["id"], kind="evaluations")["evaluations"], [result])
        retry = self.invoke("retry", id=run["id"], step="summary", request_id="retry")
        self.assertEqual(retry["nodes"]["source"]["reused_from"], run["id"])
        diff = self.invoke("compare", left=run["id"], right=retry["id"])
        self.assertEqual(diff["changed_steps"], ["summary"])

    def test_bounded_paging_poll_and_no_mutation_replay(self):
        for i in range(30):
            self.invoke("create_agent", name="page", kind="record", description="☃" * 1000)
        revisions, cursor = [], 0
        while cursor is not None:
            result = self.invoke("list_agents", name="page", offset=cursor)
            revisions.extend(a["revision"] for a in result["agents"])
            cursor = result.get("next_offset")
        self.assertEqual(revisions, list(range(30, 0, -1)))
        run = self.invoke("run", **TASK)
        with patch.object(client.time, "sleep", side_effect=lambda _: self.state["runs"][0].update(status="paused")):
            self.assertEqual(self.invoke("inspect", id=run["id"], wait_seconds=2)["status"], "paused")
        request = Mock(side_effect=OSError("private"))
        result = client.Host(request).call_tool("pachyderm_run", TASK)
        self.assertNotIn("private", result["error"])
        self.assertTrue(result["audit_unconfirmed"])
        self.assertEqual([c.args[0] for c in request.call_args_list], ["/api", "/audit"])

    def test_audit_once_per_call_including_reads_polls_rejections_and_failures(self):
        run = self.invoke("run", **TASK)
        with patch.object(client.time, "sleep", side_effect=lambda _: self.state["runs"][0].update(status="paused")):
            self.invoke("inspect", id=run["id"], wait_seconds=2)
        self.invoke("history", conversation="chat")
        self.host.call_tool("pachyderm_run", dict(TASK, message="conflicting input"))
        self.host.call_tool("private-tool-name", {"secret": "private"})
        self.assertEqual(self.audit, [
            dict(tool="pachyderm_run", outcome="success", run_id=run["id"]),
            dict(tool="pachyderm_inspect", outcome="success", run_id=run["id"]),
            dict(tool="pachyderm_history", outcome="success", run_id=None),
            dict(tool="pachyderm_run", outcome="error", run_id=None),
            dict(tool="unknown", outcome="error", run_id=None)])
        self.assertEqual([c.args[0] for c in self.host.request.call_args_list].count("/api"), 5)

    def test_history_cursor_is_stable_as_reads_append_events(self):
        for i in range(45):
            model.event(self.state, "system", "created", str(i))
        events, offset = [], 0
        for _ in range(3):
            reply = self.invoke("history", kind="events", offset=offset)
            model.event(self.state, model.CLIENT, "mcp_success", "pachyderm_history")
            events.extend(row["detail"] for row in reply["events"])
            offset = reply.get("next_offset")
        self.assertIsNone(offset)
        self.assertEqual(events, [str(i) for i in reversed(range(45))])

    def test_lost_audit_acknowledgement_preserves_mutation_without_retry(self):
        for failure in (OSError("private"), {"error": "private"}):
            request = Mock(side_effect=[dict(id="a" * 32, status="queued", nodes={}), failure])
            result = client.Host(request).call_tool("pachyderm_run", TASK)
            self.assertEqual(result, dict(id="a" * 32, status="queued", nodes={}, audit_unconfirmed=True))
            self.assertEqual([c.args[0] for c in request.call_args_list], ["/api", "/audit"])
            self.assertEqual(request.call_args.args[1],
                             dict(tool="pachyderm_run", outcome="success", run_id="a" * 32))

    def test_serve_uses_only_manager_identity(self):
        with patch.object(client, "link") as link, patch.object(client, "serve_tools") as serve:
            self.assertEqual(client.serve(Namespace(runtime="./synthetic")), 0)
            link.assert_called_once_with(Path("synthetic").resolve(), "manager")
            self.assertIs(serve.call_args.args[0].request, link.return_value.__enter__.return_value)

    def test_codex_defaults_to_active_cli_even_with_local_manager_and_preserves_arguments(self):
        with TemporaryDirectory() as tmp:
            caller = Path(tmp).resolve()
            root = caller / "agent manager"
            root.mkdir()
            for name in ("pam", "pamcodex"):
                shutil.copy(Path(__file__).resolve().parents[2] / name, root)
            shim = root / "codex"
            shim.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$@"\n')
            shim.chmod(0o700)
            env = {"PATH": str(root) + os.pathsep + os.environ["PATH"]}
            for installed in (False, True):
                if installed:
                    profile = root / ".runtime/native/platform/manager"
                    profile.mkdir(parents=True)
                    (profile / "tls.crt").touch()
                for launcher in ([root / "pamcodex"], [root / "pam", "codex"]):
                    with self.subTest(launcher=launcher, installed=installed):
                        args = ["exec", "example prompt"]
                        out = subprocess.check_output(launcher + args, cwd=caller, text=True, env=env)
                        lines = out.splitlines()
                        self.assertEqual(lines[0], str(caller))
                        self.assertIn(f"mcp_servers.pachyderm.command={root}/pam", lines)
                        self.assertIn('mcp_servers.pachyderm.args=["pachctl"]', lines)
                        settings, = [s for s in lines if s.startswith("mcp_servers.pachyderm.env_vars=")]
                        self.assertTrue({"PACH_CONFIG", "PACH_CONTEXT", "PACHD_ADDRESS"} <=
                                        set(json.loads(settings.split("=", 1)[1])))
                        self.assertEqual(lines[-2:], args)
            for option, expected in (("--manager", ["pachctl", "--manager"]), ("--legacy", ["mcp"]),
                                     ("--read-only", ["pachctl", "--read-only"]),
                                     ("--allow-delete", ["pachctl", "--allow-delete"])):
                out = subprocess.check_output([root / "pamcodex", option, "mcp", "list"], cwd=caller,
                                              text=True, env=dict(env, PACH_CONTEXT="private-choice"))
                setting, = [s for s in out.splitlines() if s.startswith("mcp_servers.pachyderm.args=")]
                self.assertEqual(json.loads(setting.split("=", 1)[1]), expected)
                self.assertNotIn("private-choice", out)
                self.assertEqual(out.splitlines()[-2:], ["mcp", "list"])
