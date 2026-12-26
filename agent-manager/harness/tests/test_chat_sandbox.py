"""Offline broker tests. A trusted pipe fixture stands in for the attached Docker CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from pach_harness import chat_sandbox as sandbox


CID = "e" * 64
NAME = "pam-chat-" + "f" * 32
SOCKET = f"unix://{Path.home()}/.docker/run/docker.sock"


def inspection():
    return dict(Id=CID, Name="/" + NAME, State={"Status": "created"}, Mounts=[],
                Config=dict(Image=sandbox._IMAGE, Labels={sandbox._LABEL: NAME}, User="65534:65534",
                            Entrypoint=["/usr/bin/env"], Cmd=sandbox._command(), WorkingDir="/tmp"),
                HostConfig=dict(Privileged=False, CapAdd=None, CapDrop=["ALL"], AutoRemove=True,
                                NetworkMode="none", IpcMode="none", PidMode="", Devices=None, Binds=None,
                                Tmpfs={"/tmp": sandbox._TMP}, ReadonlyRootfs=True, LogConfig={"Type": "none"},
                                SecurityOpt=["no-new-privileges"], Memory=2**27, MemorySwap=2**27,
                                PidsLimit=32, NanoCpus=500_000_000, Ulimits=[
                                    dict(Name=name, Soft=n, Hard=n) for name, n in (
                                        ("nofile", 64), ("core", 0), ("cpu", 6))]))


class BrokerTests(unittest.TestCase):
    def test_invalid_code_is_never_submitted(self):
        with patch.object(sandbox, "_docker") as cli:
            for code in ("", "  ", "a\0b", "\ud800", "x" * 16385, "é" * 8193, None):
                with self.assertRaises(sandbox.SandboxError):
                    sandbox.run_python(code, lambda: None)
            cli.assert_not_called()

    def test_context_must_be_local_and_cli_gets_no_ambient_auth(self):
        with patch.dict(os.environ, {"PAM_MODEL_API_KEY": "private", "DOCKER_HOST": "tcp://other"}):
            self.assertEqual(set(sandbox._environment()), {"HOME", "PATH"})
        with patch.object(sandbox, "_docker", return_value="tcp://other") as cli:
            with self.assertRaisesRegex(sandbox.SandboxError, "local Docker"):
                sandbox.run_python("print(1)", lambda: None)
            self.assertEqual(cli.call_count, 1)

    def test_cli_failure_omits_private_diagnostics(self):
        with patch.object(sandbox.subprocess, "run",
                          side_effect=subprocess.CalledProcessError(1, "private", stderr=b"private")):
            with self.assertRaises(sandbox.SandboxError) as result:
                sandbox.run_python("print(1)", lambda: None)
            self.assertNotIn("private", str(result.exception))

    def test_create_and_verify_fail_closed(self):
        with patch.object(sandbox, "_docker", return_value=CID) as cli:
            self.assertEqual(sandbox._create(NAME), CID)
            cmd = cli.call_args.args
            for flag in ("--pull=never", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
                         "--security-opt=no-new-privileges", "--pids-limit=32", "--log-driver=none",
                         "--memory=128m", "--cpus=0.5", "--ipc=none", "--signal=KILL", "10s"):
                self.assertIn(flag, cmd)
            for flag in ("--volume", "--mount", "--privileged", "--env-file", "--env", "-c"):
                self.assertNotIn(flag, cmd)
        with patch.object(sandbox, "_docker", return_value=json.dumps([inspection()])):
            sandbox._verify(CID, NAME)
        for area, field, value in (("Config", "Image", "other"), ("Config", "User", "root"),
                                   ("HostConfig", "Privileged", True), ("HostConfig", "NetworkMode", "host"),
                                   ("HostConfig", "Memory", 0), ("HostConfig", "Binds", ["foreign"]),
                                   ("HostConfig", "CapAdd", ["other"]), ("HostConfig", "Devices", ["other"]),
                                   ("HostConfig", "SecurityOpt", []), ("HostConfig", "ReadonlyRootfs", False)):
            item = inspection()
            item[area][field] = value
            with self.subTest(field=field), patch.object(sandbox, "_docker", return_value=json.dumps([item])):
                with self.assertRaises(sandbox.SandboxError):
                    sandbox._verify(CID, NAME)

    def test_reap_only_the_attempt_after_lost_create_response(self):
        with patch.object(sandbox, "uuid4") as ident, patch.object(sandbox, "_docker") as cli:
            ident.return_value.hex = NAME.removeprefix("pam-chat-")
            cli.side_effect = [SOCKET, sandbox.SandboxError("lost"), CID + " " + NAME, CID, ""]
            with self.assertRaisesRegex(sandbox.SandboxError, "lost"):
                sandbox.run_python("print(1)", lambda: None)
            self.assertEqual(cli.call_args_list[3].args, ("container", "rm", "--force", "--volumes", CID))
            self.assertIn("label=" + sandbox._LABEL + "=" + NAME, cli.call_args_list[-1].args)

    def test_cleanup_cannot_hide_mismatched_or_ambiguous_resources(self):
        for found in (CID + " other", "b" * 64 + " " + NAME, CID + " " + NAME + "\n" + CID + " other"):
            with patch.object(sandbox, "_docker", return_value=found) as cli:
                with self.assertRaisesRegex(sandbox.SandboxError, "removal"):
                    sandbox._remove(NAME, CID)
                self.assertEqual(cli.call_count, 1)
        with patch.object(sandbox, "_docker", side_effect=sandbox.SandboxError("private")):
            with self.assertRaisesRegex(sandbox.SandboxError, "removal"):
                sandbox._remove(NAME, CID)

    def run_fixture(self, trusted_script, check=lambda: None):
        # The inert submitted source is never interpreted by the fixture.
        real = subprocess.Popen
        def start(args, **kwargs):
            self.assertEqual(args, ["docker", "--context", "desktop-linux", "start",
                                    "--attach", "--interactive", CID])
            return real([sys.executable, "-IBS", "-c", trusted_script], **kwargs)
        with patch.object(sandbox, "_docker", return_value=SOCKET), \
                patch.object(sandbox, "_create", return_value=CID), patch.object(sandbox, "_verify"), \
                patch.object(sandbox.subprocess, "Popen", side_effect=start), \
                patch.object(sandbox, "_remove") as remove:
            try:
                return sandbox.run_python("not executable text", check)
            finally:
                remove.assert_called_once()
                self.assertEqual(remove.call_args.args[1], CID)

    def test_attached_output_and_script_error_are_separate(self):
        result = self.run_fixture('import sys; print(sys.stdin.read()); print("note", file=sys.stderr); sys.exit(3)')
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["stdout"], "not executable text\n")
        self.assertEqual(result["stderr"], "note\n")
        self.assertGreater(result["elapsed_s"], 0)

    def test_combined_output_limit_stops_and_cleans_up(self):
        with self.assertRaisesRegex(sandbox.SandboxError, "output limit"):
            self.run_fixture('import sys; sys.stdin.read(); print("a"*9000); print("b"*9000, file=sys.stderr)')

    def test_timeout_stops_and_cleans_up(self):
        with patch.object(sandbox, "_SECONDS", 0.1):
            with self.assertRaisesRegex(sandbox.SandboxError, "10-second"):
                self.run_fixture('import time; time.sleep(30)')

    def test_cancellation_during_execution_propagates_after_cleanup(self):
        class Stop(Exception):
            pass
        start = time.monotonic()
        def check():
            if time.monotonic() - start >= 0.15:
                raise Stop
        with self.assertRaises(Stop):
            self.run_fixture('import time; time.sleep(30)', check)
        self.assertLess(time.monotonic() - start, 3)
