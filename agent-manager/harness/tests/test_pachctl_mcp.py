"""Native MCP requests through the real stdio adapter with isolated CLI and Manager peers."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness import pachctl_mcp as native, platform_service as service, platform_model as model
from pach_harness.pachctl_runner import CommandError
from pach_harness.mcp_adapter import _pipeline_tools
from test_mcp_adapter import HELLO, READY, lines, rpc
from test_platform_service import FakeJournal


BINARY = "/tmp/isolated/pachctl"
ROOT = Path(__file__).resolve().parents[2]
SPEC = {"pipeline": {"name": "scale"}, "transform": {"cmd": ["cat", "/pfs/in/a"]},
        "input": {"pfs": {"repo": "in", "glob": "/*"}}}


class NativeHostTests(unittest.TestCase):
    def setUp(self):
        self.host = native.Host(BINARY)
        self.run = self.enterContext(patch.object(native, "run", return_value=b""))

    def invoke(self, action, **args):
        result = self.host.call_tool("pachctl_" + action, args)
        self.assertNotIn("error", result)
        return result

    def test_discovery_and_invocation_obey_the_same_mode(self):
        for options, count in (({}, 61), ({"read_only": True}, 44), ({"allow_delete": True}, 70)):
            host = native.Host(BINARY, **options)
            tools = {t["name"]: t for t in host.list_tools()}
            self.assertEqual(len(tools), count)
            for name, tool in tools.items():
                schema = tool["inputSchema"]
                self.assertFalse(schema["additionalProperties"])
                self.assertTrue(set(schema["required"]) <= schema["properties"].keys())
                if options.get("read_only"):
                    self.assertTrue(tool["annotations"]["readOnlyHint"])
            for name, args in [("create_repo", {"repo": "in"}), ("delete_repo", {"repo": "in"}),
                               ("create_job", {}), ("exec", {"command": "pachctl list repo"}),
                               ("delete_all", {}), ("auth_get_robot_token", {}), ("config_set_active_context", {})]:
                tool = "pachctl_" + name
                result = host.call_tool(tool, args)
                self.assertEqual("error" not in result, tool in tools)
        self.assertEqual(self.run.call_count, 3)

    def test_native_positionals_repeated_flags_and_implicit_project(self):
        self.run.return_value = b'{"job":{"id":"one"}}\n{"job":{"id":"two"}}'
        reply = self.invoke("list_job", raw=True, pipeline="metrics", state=["running", "starting"],
                            input=["a@master", "b@dev"], **{"all-projects": True})
        self.assertEqual([r["job"]["id"] for r in reply["records"]], ["one", "two"])
        self.run.assert_called_once_with(BINARY, [
            "--no-color", "list", "job", "--no-pager", "--raw=true", "--all-projects=true",
            "--input=a@master", "--input=b@dev", "--pipeline=metrics", "--state=running", "--state=starting"], b"")
        self.run.return_value = b""
        self.assertEqual(self.invoke("list_repo", raw=True), {"records": []})
        self.assertEqual(self.run.call_args.args[1], ["--no-color", "list", "repo", "--raw=true"])
        self.invoke("inspect_datum", job="pipe@abc", datum="datum-id", project="alpha")
        self.assertEqual(self.run.call_args.args[1],
                         ["--no-color", "inspect", "datum", "--project=alpha", "--", "pipe@abc", "datum-id"])
        self.invoke("create_branch", branch="data@master", provenance=["one@master", "two@master"])
        self.assertEqual(self.run.call_args.args[1][-4:],
                         ["--provenance=one@master", "--provenance=two@master", "--", "data@master"])

    def test_create_pipeline_commit_and_wait_use_real_cli_grammar(self):
        self.invoke("create_repo", repo="in", project="demo", description="--help ; $(echo data)")
        self.assertEqual(self.run.call_args.args[1],
                         ["--no-color", "create", "repo", "--project=demo",
                          "--description=--help ; $(echo data)", "--", "in"])
        self.invoke("create_pipeline", spec=SPEC, project="demo", **{"dry-run": True})
        _, argv, data = self.run.call_args.args
        self.assertEqual(argv, ["--no-color", "create", "pipeline", "--file=-", "--project=demo", "--dry-run=true"])
        self.assertEqual(json.loads(data), SPEC)
        self.invoke("list_datum", spec=SPEC)
        self.assertEqual(self.run.call_args.args[1:], (["--no-color", "list", "datum", "--file=-"], data))
        self.invoke("list_datum", job="pipe@abc")
        self.assertEqual(self.run.call_args.args[1:], (["--no-color", "list", "datum", "--", "pipe@abc"], b""))
        self.invoke("start_commit", branch="in@master", message="first")
        self.assertEqual(self.run.call_args.args[1][-3:], ["--message=first", "--", "in@master"])
        self.invoke("put_file", path="in@abc:/a", stdin="π\n")
        self.assertEqual(self.run.call_args.args[1:],
                         (["--no-color", "put", "file", "--file=-", "--progress=false", "--", "in@abc:/a"],
                          "π\n".encode()))
        self.invoke("finish_commit", commit="in@abc")
        self.assertEqual(self.run.call_args.args[1], ["--no-color", "finish", "commit", "--", "in@abc"])
        self.invoke("wait_job", job="scale@abc", raw=True)
        self.assertEqual(self.run.call_args.args[1], ["--no-color", "wait", "job", "--raw=true", "--", "scale@abc"])

    def test_never_reparse_arguments_or_retry_failures(self):
        self.invoke("inspect_repo", repo="--help")
        self.assertEqual(self.run.call_args.args[1][-2:], ["--", "--help"])
        self.run.reset_mock()
        self.run.side_effect = CommandError("Outcome uncertain.")
        self.assertEqual(self.host.call_tool("pachctl_create_repo", {"repo": "in"}), {"error": "Outcome uncertain."})
        self.run.assert_called_once()

    def test_no_shell_flags_local_paths_context_override_or_ambiguous_mutations(self):
        for name, args in [
                ("get_file", dict(path="x@master:/x", output="some-file")),
                ("put_file", dict(path="x@master:/x", file="/private")),
                ("put_file", dict(path="x@master:/x", stdin="", stdin_base64="YWJj")),
                ("put_file", dict(path="x@master:/x", stdin_base64="!")),
                ("diff_file", {"new": "x@master:/x", "diff-command": "anything"}),
                ("create_pipeline", {"spec": SPEC, "push-images": True}),
                ("create_pipeline", {"spec": dict(SPEC, update=True)}),
                ("create_pipeline", {"spec": dict(SPEC, dryRun=True)}),
                ("create_pipeline", {"spec": {"pipeline": {"name": "p", "project": {"name": "x"}}}, "project": "y"}),
                ("create_pipeline", {"spec": {"pipeline": {"name": "p", "project": {}}}, "project": "y"}),
                ("create_pipeline", {"spec": {"pipeline": {"name": "p", "project": {"name": None}}}}),
                ("create_pipeline", dict(file="https://invalid.test/")),
                ("list_datum", dict(spec=SPEC, job="pipe@id")),
                ("list_datum", {}), ("list_repo", dict(context="other")),
                ("list_repo", dict(output="json")), ("list_repo", dict(raw=1)),
                ("list_repo", {"project": "a", "all-projects": True}),
                ("list_job", dict(state="running")), ("list_job", dict(state=["bad\x00"])),
                ("list_commit", dict(number=-1)), ("list_commit", dict(number=False)),
                ("inspect_job", dict(id="manager-id", step="job")), ("logs", dict(follow=True)),
                ("stop_job", dict(job="a" * 32, project="demo")), ("logs", dict(tail=1)),
                ("list_pipeline", dict(raw=True, spec=True)), ("list_job", dict(raw=True, output="yaml"))]:
            with self.subTest(name=name, args=args):
                self.assertIn("error", self.host.call_tool("pachctl_" + name, args))
        self.run.assert_not_called()

    def test_raw_job_and_pipeline_metadata_strip_internal_credentials_from_both_renderings(self):
        for tool, args in [("inspect_job", {"job": "pipe@123"}), ("list_job", {}),
                           ("wait_job", {"job": "123"}), ("list_pipeline", {}),
                           ("inspect_pipeline", {"pipeline": "pipe"})]:
            params = dict(name="pachctl_" + tool, arguments=dict(args, raw=True))
            self.run.return_value = b'{"auth_token":"private","jobs":[{"authToken":"private","id":"123"}]}'
            reply = _pipeline_tools(self.host, "tools/call", params)
            self.assertNotIn("private", json.dumps(reply))
            self.assertEqual(reply["structuredContent"]["records"], [{"jobs": [{"id": "123"}]}])
            for bad in (b'{"auth_token":"private"', b'private\xff', b'"private"', b'{}tail private'):
                self.run.return_value = bad
                reply = _pipeline_tools(self.host, "tools/call", params)
                self.assertTrue(reply["isError"])
                self.assertNotIn("private", json.dumps(reply))

    def test_file_text_and_binary_round_trip(self):
        for data, field, value in [(b"abc\n", "text", "abc\n"), (b"\xff", "data", "/w=="), (b"", "text", "")]:
            self.run.return_value = data
            reply = self.invoke("get_file", path="data@master:/blob")
            self.assertEqual(reply[field], value)
            self.assertEqual(reply["size_bytes"], len(data))
            self.invoke("put_file", path="copy@master:/blob", **{"stdin" if field == "text" else "stdin_base64": value})
            self.assertEqual(self.run.call_args.args[2], data)

    def test_active_context_checked_again_before_each_manager_operation(self):
        journal, pps = FakeJournal(), Mock(project="pam-chat")
        pps._run.return_value = b'{"deployment_id":"id1","other":"private"}'
        service_manager = service.Manager(journal, pps)
        self.addCleanup(service_manager.pool.shutdown)
        def request(path, body):
            if path == "/audit":
                return service_manager.audit(body)
            return service_manager.api(model.CLIENT, **body)
        host = native.Host(BINARY, manager=native.platform_client.Host(request))
        self.assertEqual(len(host.list_tools()), 97)
        self.assertRaises(model.Rejected, service_manager.api, "unknown", "target", {})
        self.assertRaises(model.Rejected, service_manager.api, model.CLIENT, "target", {"project": "other"})
        self.assertEqual(service_manager.api(model.CLIENT, "target", {}), dict(project="pam-chat", deployment_id="id1"))
        with patch.object(service, "CONFIG", replace(service.CONFIG, deployment="fixed")):
            self.assertEqual(service_manager.api(model.CLIENT, "target", {})["deployment_id"], "fixed")
        pps._run.assert_called_once_with("inspect", "cluster", "--raw")
        profile = b'{"project":"pam-chat","session_token":"secret"}'
        with patch.object(native.pachctl_context, "run", side_effect=[
                b"pilot\n", profile, b'{"deployment_id":"id1"}', b"other\n", b'{"project":"other"}',
                b"pilot\n", profile, b'{"deployment_id":"id2"}', b"pilot\n", profile, b'{"deployment_id":"id1"}']):
            state = host.call_tool("pachyderm_state", {})
            self.assertEqual((state["context"], state["deployment_id"]), ("pilot", "id1"))
            self.assertNotIn("secret", json.dumps(state))
            for mismatch in ("project", "deployment"):
                reply = host.call_tool("pachyderm_create_repo", {"name": "managed"})
                self.assertIn(mismatch, reply["error"])
                self.assertNotIn("repos", service_manager.state)
            reply = host.call_tool("pachyderm_create_repo", {"name": "managed"})
            self.assertEqual(reply["status"], "creating")
        self.run.assert_not_called()
        host.call_tool("pachctl_list_repo", {})
        self.run.assert_called_once()

    def test_manager_target_is_required_before_dispatch(self):
        request = Mock(return_value={"error": "Unknown Manager action."})
        host = native.Host(BINARY, manager=native.platform_client.Host(request))
        self.assertIn("error", host.call_tool("pachyderm_create_repo", {"name": "a"}))
        request.assert_called_once_with("/api", dict(action="target", args={}))


class NativeStdioTests(unittest.TestCase):
    def test_launcher_preserves_callers_config_and_context_with_no_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            cli = root / "pachctl"
            cli.write_text("""#!/bin/sh
set -eu
test "$PACH_CONFIG" = "$HOME/test config"
test "$PWD" = "$HOME"
test "$PACHD_ADDRESS" = "grpc://test:1234"
case "$*" in
  'config get active-context') echo "$PACH_CONTEXT";;
  'config get context -- testing') echo '{"project":"work","session_token":"test-secret"}';;
  '--no-color list repo --raw=true') echo '{"repo":{"name":"source"}}';;
  *) exit 1;;
esac
""")
            cli.chmod(0o700)
            env = dict(PATH=directory + os.pathsep + os.environ["PATH"], PACH_CONTEXT="testing",
                       PACH_CONFIG="test config", PACHD_ADDRESS="grpc://test:1234",
                       PAM_PACHCTL="./pachctl", HOME=str(root))
            data = lines(HELLO, READY, rpc(1, "tools/list"),
                         rpc(2, "tools/call", name="pachctl_config_get_active_context"),
                         rpc(3, "tools/call", name="pachctl_list_repo", arguments={"raw": True}),
                         rpc(4, "tools/call", name="pachctl_create_repo", arguments={"repo": "blocked"}))
            out = subprocess.run([ROOT / "pam", "pachctl", "--read-only"], env=env, cwd=root, input=data,
                                 capture_output=True, timeout=12, check=True)
            self.assertNotIn(b"test-secret", out.stdout + out.stderr)
            hello, tools, context, repos, blocked = [json.loads(line)["result"] for line in out.stdout.splitlines()]
            self.assertIn("pachctl_config_get_active_context", hello["instructions"])
            self.assertEqual(len(tools["tools"]), 44)
            self.assertEqual(context["structuredContent"], dict(context="testing", project="work"))
            self.assertEqual(repos["structuredContent"]["records"][0]["repo"]["name"], "source")
            self.assertTrue(blocked["isError"])
