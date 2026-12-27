"""Portable worker routing, readiness and bounded provider transport."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import kube_model as model, platform_worker as worker


class WorkerTests(unittest.TestCase):
    def test_portable_never_falls_back_to_host_tools(self):
        with patch.dict(os.environ, PAM_SANDBOX_DRIVER="kubernetes", PAM_PORTABLE="true"), \
                patch.object(worker.kube_sandbox, "probe", return_value=False), \
                patch.object(worker.kube_sandbox, "invoke", return_value={"text": "done"}) as invoke, \
                patch.object(worker.live_shell, "LiveOpenShell") as shell:
            task = dict(attempt_id="a" * 32, kind="record", message="hello", inputs={})
            self.assertFalse(worker.probe(Path("/test")))
            check = Mock()
            self.assertEqual(worker.execute(Path("/test"), task, check)["text"], "done")
            invoke.assert_called_once_with(task, check)
            os.environ["PAM_SANDBOX_DRIVER"] = "vm"
            with self.assertRaises(ValueError):
                worker.probe(Path("/test"))
            shell.assert_not_called()

    def test_only_accepted_heartbeat_touches_readiness(self):
        with patch.dict(os.environ, PAM_SANDBOX_DRIVER="kubernetes", PAM_PORTABLE="true"), \
                patch.object(worker.Path, "touch") as touch:
            service = worker.Worker(Path("/test"))
            self.addCleanup(service.pool.shutdown)
            service.channel = Mock(return_value={"error": "denied"})
            with self.assertRaises(OSError):
                service.cycle(False)
            touch.assert_not_called()
            service.channel.return_value = {}
            service.cycle(True)
            touch.assert_called_once_with(mode=0o600)
            self.assertTrue(service.channel.call_args.args[1]["llama"])


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, dict(PAM_MODEL_NAME="restricted-model",
                          PAM_MODEL_ENDPOINT="https://provider.example/api/v1/chat/completions"), clear=True))
        self.connect = self.enterContext(patch.object(model, "HTTPSConnection"))
        self.response = self.connect.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.headers.get_content_type.return_value = "application/json"
        self.message = dict(role="assistant", content="public response")
        self.choice = dict(finish_reason="stop", message=self.message)
        self.usage = dict(prompt_tokens=300, completion_tokens=4)
        self.response.read.side_effect = lambda _: json.dumps(
            dict(choices=[self.choice], usage=self.usage)).encode()
        self.key = Path(self.enterContext(TemporaryDirectory())) / "key"
        self.key.write_text("synthetic-token\n")
        os.environ["PAM_MODEL_API_KEY_FILE"] = str(self.key)

    def test_private_credentials_and_endpoint_bound_to_broker(self):
        self.assertTrue(model.configured())
        result = model.complete([dict(role="user", content="data")], 90, Mock())
        self.assertEqual(result, dict(text="public response", model="restricted-model",
                                      input_tokens=300, output_tokens=4))
        self.connect.assert_called_once()
        self.assertEqual(self.connect.call_args.args, ("provider.example", 443))
        method, path, payload, headers = self.connect.return_value.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/v1/chat/completions"))
        self.assertEqual(headers["Authorization"], "Bearer synthetic-token")
        self.assertEqual(json.loads(payload)["max_tokens"], 90)
        self.assertNotIn(b"synthetic-token", payload)
        self.assertNotIn("synthetic-token", json.dumps(result))

    def test_rejects_redirects_truncation_bad_usage_tools_and_key_echo(self):
        cases = [(self.response, "status", 302), (self.usage, "completion_tokens", 91),
                 (self.usage, "prompt_tokens", -1), (self.message, "content", "synthetic-token"),
                 (self.message, "tool_calls", [{}]), (self.choice, "finish_reason", "length")]
        for item, field, value in cases:
            with self.subTest(field=field):
                change = patch.dict(item, {field: value}) if type(item) is dict else patch.object(item, field, value)
                with change, self.assertRaises(model.AgentError) as exc:
                    model.complete([], 90, Mock())
                self.assertNotIn("synthetic-token", str(exc.exception))
        self.assertEqual(self.connect.call_count, len(cases))

    def test_malformed_configuration_never_contacts_model(self):
        for url in ("http://model/v1/chat/completions", "https://u:p@host/v1/chat/completions",
                    "https://model/other", "https://model/v1/chat/completions?x=secret"):
            with patch.dict(os.environ, PAM_MODEL_ENDPOINT=url), self.assertRaises(model.AgentError):
                model.complete([], 90, Mock())
        del os.environ["PAM_MODEL_ENDPOINT"]
        self.assertFalse(model.configured())
        self.connect.assert_not_called()

    def test_cancelled_lease_prevents_inference(self):
        with self.assertRaisesRegex(model.AgentError, "cancelled"):
            model.complete([], 90, Mock(side_effect=model.AgentError("cancelled")))
        self.connect.assert_not_called()
