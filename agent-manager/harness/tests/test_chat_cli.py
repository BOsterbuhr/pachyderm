"""Check launcher behavior without accessing any real model or launching a native browser."""
from argparse import Namespace
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import chat


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.args = Namespace(data_dir=self.root, port=0, no_open=False,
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

    def test_no_ambient_model_key_sent_to_pilot_and_cleanup(self):
        self.args.endpoint = self.args.model = None
        with patch.object(chat, "_tunnel") as tunnel:
            tunnel.return_value.__enter__.return_value = object(), "http://127.0.0.1:9001/v1/chat/completions"
            with ExitStack() as stack:
                config, _, remote, _ = chat._profile(self.args, stack)
                self.assertEqual(config["key"], "")
                self.assertFalse(remote)
            tunnel.return_value.__exit__.assert_called_once()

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
