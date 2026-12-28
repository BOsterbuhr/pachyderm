"""Linux smoke CLI with a local fixture MCP peer and no cluster access."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

DEPLOY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY))
import smoke


def fixture():
    sys.path.insert(0, str(DEPLOY.parent / "harness"))
    from pach_harness import mcp_adapter, mcp_guest, platform_client, platform_model as model
    from pach_harness.chat_adapter import encode
    from pach_harness.platform_views import project_view
    assert sys.argv[1:3] == ["platform", "--runtime"]
    assert os.environ["PAM_MANAGER_PORT"] == "18882"
    root = Path(sys.argv[3])
    case = os.environ["CASE"]
    state = model.seed()
    for a in state["agents"]:
        name = "agent-" + a["name"] + "-v1"
        a.update(status="deployed", pin=dict(pipeline=name, repo="in-" + name, version="1", spec_commit=uuid4().hex))

    def request(path, body):
        if path == "/audit":
            return {}
        with (root / "calls").open("a") as log:
            print(json.dumps(body), file=log)
        if body["action"] == "get_file":
            args = body["args"]
            assert args["filename"] == "output.txt" and args["step"] == "statistics"
            node = model._run(state, args["id"])["nodes"][args["step"]]
            text = node["text"] if case != "stale-text" else "private stale output"
            return dict(text=text, filename=args["filename"], sha256=sha256(text.encode()).hexdigest(),
                        commit=node["commit"] if case != "stale-commit" else "0" * 32)
        if body["action"] in ("overview", "preview_run", "dag"):
            if case == "legacy":
                return {"error": "Unknown Manager action."}
            view = dict(state, broker={"online": case != "offline"}, models=[], project="fixture",
                        native_reads=case in ("native", "stale-text", "stale-commit"))
            return project_view(view, body["action"], body["args"])
        if body["action"] == "state":
            assert case == "legacy" and body["args"] == {}
            return dict(state, broker={"online": True}, models=[])
        result = model.apply(state, model.CLIENT, **body)
        if body["action"] == "run":
            if case == "lost":
                return {"error": "private credentials and " + str(root)}
            if case == "slow":
                time.sleep(30)
            return result
        if result["status"] != "completed":
            for key, node in result["nodes"].items():
                parents = {p: result["nodes"][p]["text"] for p in node["needs"]}
                args = dict(message=result["message"] if not parents else "", inputs=parents)
                payload = dict(id="test", jsonrpc="2.0", method="tools/call", params=dict(name=key, arguments=args))
                text = mcp_guest.handle(payload)["result"]["content"][0]["text"]
                if case == "wrong-mean" and key == "statistics":
                    text = '{"record":{"count":3,"mean":999}}'
                node.update(status="completed", verified=case != "unverified", text=text,
                            commit="1" * 32 if case == "repeat" else uuid4().hex,
                            attempt_id=uuid4().hex, output_sha256=sha256(encode({"text": text})).hexdigest())
                if case == "changed" and len(state["runs"]) == 2:
                    node.update(revision=2, pipeline="agent-" + key + "-v2")
            result["status"] = "completed"
        return result

    host = platform_client.Host(request)
    if case == "missing":
        host.list_tools = lambda: platform_client._TOOLS[:-1]
    call = host.call_tool

    def respond(tool, args):
        reply = call(tool, args)
        if tool == "pachyderm_preview_run" and case == "bad-preview":
            reply["nodes"]["report"]["needs"] = []
        if tool == "pachyderm_dag" and case == "stale-dag":
            reply["nodes"]["statistics"]["commit"] = "0" * 32
        if tool == "pachyderm_list_files" and case == "wrong-hash":
            reply["files"][0]["sha256"] = "f" * 64
        return reply

    host.call_tool = respond
    mcp_adapter.serve_tools(host)


class SmokeTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        repo = base / "repo"
        repo.mkdir()
        self.enterContext(patch.object(smoke, "ROOT", repo))
        self.client = base / "private profile"
        profile = self.client / "native/platform/manager"
        profile.mkdir(parents=True)
        for name in ("ca.crt", "tls.crt", "tls.key", "port"):
            (profile / name).write_text("18882\n")
        command = shlex.join([sys.executable, "-B", "-S", str(Path(__file__).resolve())])
        (repo / "pam").write_text('#!/bin/sh\nexec ' + command + ' "$@"\n')
        (repo / "pam").chmod(0o700)

    def call(self, case, *args):
        log = self.client / "calls"
        log.unlink(missing_ok=True)
        buf = StringIO()
        with redirect_stdout(buf), redirect_stderr(buf), patch.dict(os.environ, CASE=case, PAM_MANAGER_PORT="9999"):
            result = smoke.main(["--runtime", str(self.client), *args])
        self.assertNotIn("private", buf.getvalue())
        self.assertNotIn(str(self.client), buf.getvalue())
        self.calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, buf.getvalue()

    def test_readiness_never_submits(self):
        result, output = self.call("ready")
        self.assertEqual(result, 0, output)
        self.assertEqual(self.calls, [dict(action="overview", args={})])
        self.assertIn(f"{len(smoke.TOOLS)} tools discovered", output)
        for case in ("offline", "missing"):
            self.assertEqual(self.call(case, "--run")[0], 1)
            self.assertFalse(any(row["action"] == "run" for row in self.calls))

    def test_follow_up_uses_existing_graph(self):
        result, output = self.call("run", "--run")
        self.assertEqual(result, 0, output)
        first, second = [row["args"] for row in self.calls if row["action"] == "run"]
        self.assertEqual(self.calls[1], dict(action="preview_run", args=dict(
            conversation=first["conversation"], steps=first["steps"])))
        graphs = [row["args"] for row in self.calls if row["action"] == "dag"]
        self.assertEqual(len(graphs), 2)
        self.assertTrue(all(view["conversation"] == first["conversation"] for view in graphs))
        self.assertNotEqual(graphs[0]["id"], graphs[1]["id"])
        self.assertEqual(first["conversation"], second["conversation"])
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertEqual(len(first["steps"]), 5)
        self.assertEqual(second.keys(), {"message", "conversation", "request_id"})
        self.assertIn("mean 20", output)
        self.assertIn("mean 30", output)
        self.assertIn("Live PFS reads unavailable", output)
        self.assertFalse(any(row["action"] == "get_file" for row in self.calls))

    def test_older_manager_falls_back_to_snapshot_without_replaying_work(self):
        result, output = self.call("legacy", "--run")
        self.assertEqual(result, 0, output)
        actions = [row["action"] for row in self.calls]
        self.assertEqual(actions[:4], ["overview", "state", "preview_run", "state"])
        self.assertEqual(actions.count("run"), 2)
        self.assertEqual(actions.count("dag"), 2)
        self.assertNotIn("get_file", actions)

    def test_live_files_match_both_turns_when_supported(self):
        result, output = self.call("native", "--run")
        self.assertEqual(result, 0, output)
        reads = [row["args"] for row in self.calls if row["action"] == "get_file"]
        self.assertEqual(len(reads), 2)
        self.assertNotEqual(reads[0]["id"], reads[1]["id"])
        self.assertEqual(output.count("live PFS output commit"), 2)

    def test_wrong_preview_never_submits_and_mismatches_prevent_follow_up(self):
        for case in ("bad-preview", "stale-dag", "wrong-hash", "stale-text", "stale-commit"):
            with self.subTest(case=case):
                result, output = self.call(case, "--run")
                self.assertEqual(result, 1, output)
                self.assertEqual(sum(row["action"] == "run" for row in self.calls), 0 if case == "bad-preview" else 1)

    def test_changed_pins_stale_commits_and_incorrect_outputs_fail(self):
        for case in ("changed", "repeat", "wrong-mean", "unverified"):
            with self.subTest(case=case):
                self.assertEqual(self.call(case, "--run")[0], 1)

    def test_missing_reply_and_timeout_never_replay(self):
        for case in ("lost", "slow"):
            with self.subTest(case=case):
                result, output = self.call(case, "--run", "--timeout", "1" if case == "slow" else "10")
                self.assertEqual(result, 1)
                self.assertEqual(sum(row["action"] == "run" for row in self.calls), 1)
                self.assertIn("Inspect the conversation", output)


if __name__ == "__main__":
    if sys.argv[1:2] == ["platform"]:
        fixture()
    else:
        unittest.main()
