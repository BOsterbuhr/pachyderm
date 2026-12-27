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
    assert sys.argv[1:3] == ["platform", "--runtime"]
    assert os.environ["PAM_MANAGER_PORT"] == "18882"
    root = Path(sys.argv[3])
    case = os.environ["CASE"]
    state = model.seed()
    for a in state["agents"]:
        a.update(status="deployed", pin=dict(pipeline="agent-" + a["name"] + "-v1"))

    def request(path, body):
        if path == "/audit":
            return {}
        with (root / "calls").open("a") as log:
            print(json.dumps(body), file=log)
        result = model.apply(state, model.CLIENT, **body)
        if body["action"] == "state":
            return dict(result, broker={"online": case != "offline"}, models=[])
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
                            output_sha256=sha256(text.encode()).hexdigest())
                if case == "changed" and len(state["runs"]) == 2:
                    node.update(revision=2, pipeline="agent-" + key + "-v2")
            result["status"] = "completed"
        return result

    host = platform_client.Host(request)
    if case == "missing":
        host.list_tools = lambda: platform_client._TOOLS[:-1]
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
        self.assertEqual(self.calls, [dict(action="state", args={})])
        for case in ("offline", "missing"):
            self.assertEqual(self.call(case, "--run")[0], 1)
            self.assertFalse(any(row["action"] == "run" for row in self.calls))

    def test_follow_up_uses_existing_graph(self):
        result, output = self.call("run", "--run")
        self.assertEqual(result, 0, output)
        first, second = [row["args"] for row in self.calls if row["action"] == "run"]
        self.assertEqual(first["conversation"], second["conversation"])
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertEqual(len(first["steps"]), 5)
        self.assertEqual(second.keys(), {"message", "conversation", "request_id"})
        self.assertIn("mean 20", output)
        self.assertIn("mean 30", output)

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
