"""Check launcher behavior without accessing any real model or launching a native browser."""
from argparse import Namespace
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from pach_harness import chat


LLAMA = "llama-3.1-8b-instruct"


class ShellLauncherTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.home / "test bin"
        self.bin.mkdir()
        (self.bin / "dirname").symlink_to(shutil.which("dirname"))
        self.script("python3", 'echo "unavailable shim" >&2\nexit 1')

    def script(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    def launch(self):
        pam = Path(__file__).resolve().parents[2] / "pam"
        return subprocess.run([pam, "chat", "--help"], cwd=self.home, capture_output=True, text=True,
                              env={"PATH": str(self.bin), "HOME": str(self.home)}, timeout=10)

    def test_versioned_python_bypasses_unusable_shim_from_another_directory(self):
        (self.bin / "python3.11").symlink_to(sys.executable)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--local-only", result.stdout)
        self.assertIn("--code-tokens", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_inactive_pyenv_interpreter_with_spaces_in_path(self):
        (self.bin / "supported python").symlink_to(sys.executable)
        self.script("pyenv", '''
if [ "$*" = "latest 3" ]; then
    echo 3.12.6
elif [ "$*" = "which python3" ] && [ "$PYENV_VERSION" = 3.12.6 ]; then
    echo "$HOME/test bin/supported python"
else
    exit 1
fi''')
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--local-only", result.stdout)

    def test_no_supported_interpreter_explains_requirement(self):
        result = self.launch()
        self.assertEqual(result.returncode, 2)
        self.assertIn("Python 3.11", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("unavailable shim", result.stderr)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.args = Namespace(data_dir=self.root, port=0, no_open=False, local_only=True, runtime=None, code_tokens=None,
                              endpoint="http://127.0.0.1:9001/v1/chat/completions", model="demo")
        self.enterContext(patch.dict(os.environ, {"PAM_MODEL_API_KEY": "synthetic-key"}))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(self.output))

    def test_launch_opens_private_loopback_tab_and_no_open_skips_it(self):
        with patch.object(chat.ChatHTTP, "handle_request", side_effect=KeyboardInterrupt), \
                patch.object(chat.webbrowser, "open_new_tab") as open_tab:
            self.assertEqual(chat.serve(self.args), 0)
            url, = open_tab.call_args.args
            self.assertRegex(url, r"^http://127\.0\.0\.1:[0-9]+/#[a-zA-Z0-9_-]{43}$")
            self.assertIn(url, self.output.getvalue())
            self.args.no_open = True
            self.assertEqual(chat.serve(self.args), 0)
            open_tab.assert_called_once()
        self.assertNotIn("synthetic-key", self.output.getvalue())
        self.assertNotIn(b"synthetic-key", (Path(self.root) / "conversations.sqlite3").read_bytes())

    def test_native_launcher_manages_only_missing_forwards_and_binds_to_deployment(self):
        root = Path(self.root)
        (root / "native/chat").mkdir(parents=True)
        (root / "native/chat/config").touch()
        for exists in (True, False):
            with self.subTest(exists=exists), ExitStack() as stack:
                stack.enter_context(patch.object(chat, "_pod", return_value="console-pod"))
                forward = stack.enter_context(patch.object(chat, "_forward"))
                forward.side_effect = [nullcontext((k, k + 1000)) for k in range(3)]
                native = stack.enter_context(patch("pach_harness.chat_native.native"))
                native.return_value = nullcontext(("writer", "sender", "deployment"))
                client = stack.enter_context(patch.object(chat.http.client, "HTTPConnection"))
                if exists:
                    reply = Mock(status=200)
                    reply.read.return_value = b'{"status":"Healthy"}'
                    client.return_value.getresponse.return_value = nullcontext(reply)
                else:
                    client.side_effect = ConnectionRefusedError
                result = chat._connect(root, stack)
                self.assertEqual(result, ("writer", "sender", "deployment", [0, 1] if exists else [0, 1, 2]))
                native.assert_called_once_with(root, 1001, 1000)
                client.assert_called_once_with("localhost", 4000, timeout=3)
                calls = [call("pod/console-pod", 18451), call("service/pachd", 30650, target=1650)]
                if not exists:
                    calls.append(call("service/pachyderm-proxy", 8080, "4000"))
                self.assertEqual(forward.call_args_list, calls)

    def test_managed_native_chat_opens_console_without_another_http_listener(self):
        self.args.endpoint = self.args.model = None
        self.args.local_only = False
        with ExitStack() as stack:
            connect = stack.enter_context(patch("pach_harness.chat_commands.connect"))
            stack.enter_context(patch.object(chat, "_connect", return_value=("writer", "sender", "deployment", [])))
            stack.enter_context(patch.object(chat, "_llama", return_value=nullcontext(
                (None, "http://127.0.0.1:19001/v1/chat/completions", "ephemeral"))))
            app = stack.enter_context(patch.object(chat, "Chat"))
            listener = stack.enter_context(patch.object(chat, "ChatHTTP"))
            browser = stack.enter_context(patch.object(chat.webbrowser, "open_new_tab"))
            stack.enter_context(patch.object(chat.time, "sleep", side_effect=KeyboardInterrupt))
            self.assertEqual(chat.serve(self.args), 0)
            browser.assert_called_once_with("http://localhost:4000/project/pam-chat/conversations?new")
            listener.assert_not_called()
            connect.assert_called_once_with("sender", app.return_value)
            self.assertNotIn("ephemeral", self.output.getvalue())

    def test_default_and_named_llama_use_only_the_managed_endpoint_and_session_key(self):
        endpoint = "http://127.0.0.1:19001/v1/chat/completions"
        self.args.endpoint = None
        for model, runtime, limit in ((None, None, None), (LLAMA, self.root, 2048)):
            self.args.model, self.args.runtime, self.args.code_tokens = model, runtime, limit
            with self.subTest(model=model), patch.object(chat, "_llama") as llama, \
                    patch.object(chat, "_tunnel") as tunnel:
                proc = object()
                llama.return_value.__enter__.return_value = proc, endpoint, "ephemeral"
                with ExitStack() as stack:
                    config, _, remote, process = chat._profile(self.args, stack)
                    self.assertIs(process, proc)
                    self.assertFalse(remote)
                    self.assertTrue(config["local_llama"])
                    self.assertFalse(config["local_qwen"])
                    self.assertEqual(config["model"], LLAMA)
                    self.assertEqual(config["endpoint"], endpoint)
                    self.assertEqual(config["key"], "ephemeral")
                    self.assertNotIn("synthetic-key", str(config))
                    self.assertEqual(config["code_tokens"], limit or 4096)
                llama.assert_called_once_with(Path(runtime) if runtime else chat._DEFAULT_DATA.parent)
                llama.return_value.__exit__.assert_called_once()
                tunnel.assert_not_called()

    def test_ctrl_c_leaves_managed_model_context_and_keeps_session_key_private(self):
        self.args.endpoint = self.args.model = None
        self.args.no_open = True
        with patch.object(chat, "_llama") as llama, \
                patch.object(chat.ChatHTTP, "handle_request", side_effect=KeyboardInterrupt) as handle:
            proc = Mock()
            proc.poll.return_value = None
            llama.return_value.__enter__.return_value = (
                proc, "http://127.0.0.1:19001/v1/chat/completions", "private-session-key")
            self.assertEqual(chat.serve(self.args), 0)
            handle.assert_called_once()
            llama.return_value.__exit__.assert_called_once()
        self.assertNotIn("private-session-key", self.output.getvalue())
        self.assertNotIn("synthetic-key", self.output.getvalue())

    def test_missing_llama_never_falls_back_or_opens_chat(self):
        self.args.endpoint = self.args.model = None
        with patch.object(chat, "_llama") as llama, patch.object(chat, "_tunnel") as tunnel, \
                patch.object(chat.webbrowser, "open_new_tab") as open_tab:
            llama.return_value.__enter__.side_effect = chat.ChatError("Local model unavailable")
            self.assertEqual(chat.serve(self.args), 2)
            open_tab.assert_not_called()
            tunnel.assert_not_called()
        self.assertIn("Local model unavailable", self.output.getvalue())
        self.assertNotIn("synthetic-key", self.output.getvalue())

    def test_explicit_endpoint_overrides_managed_model_name(self):
        self.args.model = LLAMA
        with ExitStack() as stack, patch.object(chat, "_llama") as llama:
            config, _, _, process = chat._profile(self.args, stack)
            llama.assert_not_called()
            self.assertIsNone(process)
            self.assertFalse(config.get("local_llama"))
            self.assertEqual(config["endpoint"], self.args.endpoint)
            self.assertEqual(config["code_tokens"], 512)

    def test_explicit_qwen_preserves_pilot_budget_and_cleanup_without_ambient_key(self):
        self.args.endpoint, self.args.model = None, "qwen-local"
        with patch.object(chat, "_tunnel") as tunnel:
            tunnel.return_value.__enter__.return_value = object(), "http://127.0.0.1:9001/v1/chat/completions"
            with ExitStack() as stack:
                config, _, remote, _ = chat._profile(self.args, stack)
                self.assertEqual(config["key"], "")
                self.assertEqual(config["code_tokens"], 2048)
                self.assertFalse(remote)
            tunnel.return_value.__exit__.assert_called_once()

    def test_budget_override_and_invalid_values_before_connecting(self):
        with ExitStack() as stack:
            self.assertEqual(chat._profile(self.args, stack)[0]["code_tokens"], 512)
            self.args.code_tokens = 4096
            self.assertEqual(chat._profile(self.args, stack)[0]["code_tokens"], 4096)
        self.args.endpoint = self.args.model = None
        with patch.object(chat, "_tunnel") as tunnel, patch.object(chat, "_llama") as llama:
            for value in (0, 127, 4097):
                self.args.code_tokens = value
                self.assertEqual(chat.serve(self.args), 2)
            llama.assert_not_called()
            tunnel.assert_not_called()
        self.assertIn("--code-tokens", self.output.getvalue())

    def test_invalid_endpoint_does_not_open_tab_or_disclose_a_key(self):
        with patch.object(chat.webbrowser, "open_new_tab") as open_tab:
            for endpoint in ("http://other.example/v1", "https://secret@other.example",
                             "https://example.org/api?key=secret", None):
                self.args.endpoint = endpoint
                self.assertEqual(chat.serve(self.args), 2)
            open_tab.assert_not_called()
            self.assertNotIn("secret", self.output.getvalue())

    def test_nonchat_commands_do_not_require_chat_platform_modules(self):
        with patch.dict(sys.modules, {"fcntl": None, "pach_harness.chat": None}), \
                patch.object(sys, "argv", ["pach_harness", "tree", "--help"]), \
                self.assertRaises(SystemExit) as result:
            runpy.run_module("pach_harness", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
