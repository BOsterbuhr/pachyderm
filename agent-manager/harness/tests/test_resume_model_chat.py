"""Pilot reconnect tests never contact the local cluster or load a model."""
from contextlib import ExitStack, redirect_stdout
import importlib.util
import io
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch


spec = importlib.util.spec_from_file_location("resume_chat", Path(__file__).resolve().parents[2] /
                                           "ops/resume-model-chat.py")
chat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chat)
original_healthy = chat.healthy


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "pilot/.runtime"
        self.home = self.root / "services/m09"
        self.home.mkdir(mode=0o700, parents=True)
        for name in ("local.key", "server.key", "server.crt"):
            (self.home / name).touch(mode=0o600)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        mock = self.stack.enter_context
        self.output = mock(redirect_stdout(io.StringIO()))
        self.get = mock(patch.object(subprocess, "check_output",
                                     side_effect=["docker-desktop", chat.PILOT, "pam-m09-chat"]))
        self.spawn = mock(patch.object(subprocess, "Popen"))
        self.spawn.return_value.poll.return_value = None
        self.listening = mock(patch.object(chat, "listening", return_value=True))
        self.assets = mock(patch.object(chat, "_assets", return_value=("llama-server", "model.gguf")))
        self.context = mock(patch.object(ssl, "create_default_context"))
        self.healthy = mock(patch.object(chat, "healthy", return_value=True))

    def test_already_live_probes_both_services_without_restarting(self):
        chat.resume(self.root)
        self.spawn.assert_not_called()
        self.assets.assert_not_called()
        self.assertIn("http://localhost:4000/manager/#chat", self.output.getvalue())
        self.assertEqual([call.args[1] for call in self.healthy.call_args_list], ["/manager/", "/health"])
        self.context.assert_called_once_with(cafile=str(self.home / "server.crt"))

    def test_console_uses_envoy_virtual_host_while_tls_uses_pinned_loopback(self):
        chat.resume(self.root)
        console, model = self.healthy.call_args_list
        self.assertEqual((console.args[0].host, console.args[0].port), ("localhost", 4000))
        self.assertEqual((model.args[0].host, model.args[0].port), ("127.0.0.1", 18443))

    def test_restart_missing_port_and_model_only(self):
        self.listening.side_effect = [True, True, False, True, True, False] + [True] * 5
        chat.resume(self.root)
        forward, model = self.spawn.call_args_list
        self.assertEqual(forward.args[0], [str(self.root / "bin/kubectl"), "--kubeconfig",
                         str(self.root / "kube/config"), "--context", "docker-desktop", "-n", chat.PILOT,
                         "port-forward", "--address=127.0.0.1,::1", "svc/pachd", "30600:30600"])
        self.assets.assert_called_once_with(self.root.parents[1])
        args = model.args[0]
        for flag, value in (("--host", "127.0.0.1"), ("--port", "18443"), ("--api-key-file", "local.key"),
                            ("--ssl-cert-file", "server.crt"), ("--ssl-key-file", "server.key")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertTrue(model.kwargs["start_new_session"])
        self.assertEqual(set(model.kwargs["env"]), {"HOME", "PATH"})

    def test_wrong_pilot_or_deployment_does_not_spawn(self):
        for values in (["production"], ["docker-desktop", "other"], ["docker-desktop", chat.PILOT, "other"]):
            self.get.side_effect = values
            with self.assertRaises(RuntimeError):
                chat.resume(self.root)
        self.spawn.assert_not_called()

    def test_tls_failure_is_reported(self):
        conn = MagicMock()
        conn.request.side_effect = ssl.SSLError()
        with self.assertRaisesRegex(RuntimeError, "certificate"):
            original_healthy(conn, "/health", b"ok")

    def test_child_failure_does_not_kill_existing_processes(self):
        self.listening.return_value = False
        self.spawn.return_value.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "exited"):
            chat.resume(self.root)
        self.spawn.return_value.kill.assert_not_called()
        self.spawn.return_value.terminate.assert_not_called()
