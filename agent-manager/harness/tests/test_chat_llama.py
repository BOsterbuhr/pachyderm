"""Exercise the managed model lifecycle without loading weights or calling a real provider."""
from contextlib import nullcontext
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import chat_llama as llama
from pach_harness.chat_store import ChatError


class LocalServerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.spawn = self.enterContext(patch.object(llama.subprocess, "Popen"))
        self.proc = self.spawn.return_value
        self.proc.poll.return_value = None
        self.client = self.enterContext(patch.object(llama.http.client, "HTTPConnection")).return_value
        self.enterContext(patch.object(llama.time, "sleep"))

    def install(self):
        self.enterContext(patch.object(llama, "_assets", return_value=(self.home / "server", self.home / "weights")))

    def test_missing_or_redirected_assets_fail_before_launch(self):
        with self.assertRaisesRegex(ChatError, "prepare-chat-model"):
            with llama.local_server(self.home):
                self.fail()
        (self.home / "models").symlink_to(self.home)
        with self.assertRaisesRegex(ChatError, "permissions"):
            with llama.local_server(self.home):
                self.fail()
        self.spawn.assert_not_called()

    def test_private_process_loads_then_closes_even_on_interrupt(self):
        self.install()
        ready = Mock(status=200)
        ready.read.return_value = b'{"data":[{"id":"llama-3.1-8b-instruct"}]}'
        self.client.getresponse.side_effect = [nullcontext(Mock(status=503)), nullcontext(ready)]
        with self.assertRaises(KeyboardInterrupt):
            with llama.local_server(self.home) as (process, endpoint, key):
                self.assertIs(process, self.proc)
                self.assertRegex(endpoint, r"^http://127\.0\.0\.1:\d+/v1/chat/completions$")
                cmd, = self.spawn.call_args.args
                self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")
                self.assertIn("--offline", cmd)
                self.assertIn("--no-ui", cmd)
                self.assertIn("--no-slots", cmd)
                self.assertNotIn(key, repr(self.spawn.call_args))
                self.assertEqual(set(self.spawn.call_args.kwargs["env"]), {"HOME", "PATH"})
                session = Path(cmd[cmd.index("--api-key-file") + 1])
                self.assertEqual(session.read_text(), key)
                self.assertEqual(session.parent.stat().st_mode & 0o077, 0)
                self.client.request.assert_called_with("GET", "/v1/models", headers={"Authorization": "Bearer " + key})
                raise KeyboardInterrupt()
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_called_once()
        self.assertFalse(session.exists())

    def test_wrong_model_never_receives_a_prompt_and_stalled_shutdown_is_reaped(self):
        self.install()
        wrong = Mock(status=200)
        wrong.read.return_value = b'{"data":[{"id":"other"}]}'
        self.client.getresponse.return_value = nullcontext(wrong)
        self.proc.wait.side_effect = [subprocess.TimeoutExpired("server", 8), 0]
        with self.assertRaisesRegex(ChatError, "expected Llama"):
            with llama.local_server(self.home):
                self.fail()
        self.assertEqual(self.client.request.call_count, 1)
        self.proc.kill.assert_called_once()
        self.assertEqual(self.proc.wait.call_count, 2)

    def test_early_exit_does_not_attempt_a_provider_connection(self):
        self.install()
        self.proc.poll.return_value = 1
        with self.assertRaisesRegex(ChatError, "Could not load"):
            with llama.local_server(self.home):
                self.fail()
        self.client.request.assert_not_called()
        self.proc.terminate.assert_not_called()
