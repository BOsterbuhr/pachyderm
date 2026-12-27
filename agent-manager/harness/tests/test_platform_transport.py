"""Pilot identity and private worker link tests without cluster access."""
from pathlib import Path
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pach_harness import platform_http as http, platform_link as link, platform_worker as worker


class PlatformTransportTests(unittest.TestCase):
    def test_console_checks_native_user_and_current_project_grant(self):
        with TemporaryDirectory() as home, patch.object(http, "PRIVATE", Path(home)), \
                patch.object(http.subprocess, "run") as command:
            config = Path(home) / "config"
            config.write_text(json.dumps(dict(v2=dict(contexts=dict(pam=dict(session_token="publisher"))))))
            self.assertFalse(http.reviewer("not-a-token"))
            command.assert_not_called()
            roles = []
            user = http.HUMAN
            def auth(args, **opts):
                current = Path(opts["env"]["PACH_CONFIG"])
                self.assertNotEqual(config, current)
                self.assertEqual(json.loads(current.read_text())["v2"]["contexts"]["pam"]["session_token"], "a" * 32)
                self.assertNotIn("--project", args)
                class Output:
                    stdout = (f'You are "{user}"' if args[-1] == "whoami" else
                              f'{http.HUMAN}: [{" ".join(roles)}]').encode()
                return Output()
            command.side_effect = auth
            self.assertFalse(http.reviewer("a" * 32))
            roles.append("projectViewer")
            self.assertTrue(http.reviewer("a" * 32))
            user = "user:peer@pam.local"
            self.assertFalse(http.reviewer("a" * 32))

    def test_session_denials_preserve_origin_and_classify_pachctl_errors(self):
        origin, token = "http://localhost:4000", "b" * 32
        with patch.object(http, "reviewer") as reviewer:
            for site in (None, "null", "http://localhost:4001", "https://example.com"):
                self.assertEqual((403, "origin_mismatch"), http.console_denial(site, token))
            for wrong in ("", "malformed"):
                self.assertEqual((401, "session_expired"), http.console_denial(origin, wrong))
            reviewer.assert_not_called()
            reviewer.return_value = True
            self.assertIsNone(http.console_denial(origin, token))
            reviewer.return_value = False
            self.assertEqual((403, "reviewer_required"), http.console_denial(origin, token))
            for message in (b"error: provided auth token is corrupted or has expired (try logging in again)",
                            b"error: token expiration is in the past"):
                reviewer.side_effect = http.subprocess.CalledProcessError(1, "pachctl", stderr=message)
                self.assertEqual((401, "session_expired"), http.console_denial(origin, token))
            for failure in (http.subprocess.TimeoutExpired("pachctl", 5),
                            http.subprocess.CalledProcessError(1, "pachctl", stderr=b"connection refused"),
                            OSError("internal details")):
                reviewer.side_effect = failure
                self.assertEqual((503, "verification_unavailable"), http.console_denial(origin, token))

    def test_private_tunnel_needs_no_kubernetes_configuration(self):
        with patch.dict(os.environ, PAM_MANAGER_PORT="18082"), patch.object(link, "_forward") as kube, \
                patch.object(link.ssl, "create_default_context") as context, \
                patch.object(link, "HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true}'
            with link.link(Path("/test"), "worker") as request:
                self.assertEqual({"ok": True}, request("/claim", {}))
            connect.assert_called_once_with("127.0.0.1", 18082, context=context.return_value, timeout=12)
            self.assertIn("worker", str(context.return_value.load_cert_chain.call_args))
            kube.assert_not_called()
            os.environ["PAM_MANAGER_PORT"] = "otherhost:443"
            with self.assertRaises(OSError), link.link(Path("/test"), "manager"):
                self.fail()

    def test_worker_forwards_settings_and_usage_and_never_selects_code(self):
        task = dict(attempt_id="a" * 32, kind="analyst", message="hello", inputs={},
                    instructions="summarize", memory="metric", budget=90)
        def invoke(*args, **opts):
            self.assertEqual((90, "summarize", "metric"), (opts["budget"], opts["instructions"], opts["memory"]))
            opts["metrics"].update(input_tokens=20, output_tokens=8)
            return {"text": "ok"}
        with patch.object(worker.mcp_llm, "invoke", invoke):
            result = worker.execute(Path("/test"), task, lambda: None)
            self.assertEqual({"text": "ok", "input_tokens": 20, "output_tokens": 8}, result)
        failure = worker.execute(Path("/test"), dict(task, kind="shell"), lambda: None)
        self.assertIn("error", failure)
