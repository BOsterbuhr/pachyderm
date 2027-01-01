"""Model action, artifact, and budget boundaries beyond successful DAG tests."""
import json
from threading import Event
import unittest
from unittest.mock import patch

from pach_harness import platform_autonomy as auto, platform_chat_sandbox as sandbox, platform_model as model
from pach_harness.platform_provider import Provider, ProviderError, InvalidPlan, _plan
from test_platform_conversations import CONNECTION, FIRST, ConversationHarness


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(auto.options({"autonomous": True, "retries": 0}, ""), code=True)
        self.plan = dict(name="coder", needs=[], task="Produce x.txt", tool="run_python")
        self.run = json.dumps(dict(tool="run_python", arguments=dict(code="print(2)")))
        self.done = json.dumps(dict(answer="Succeeded"))
        self.guest = self.enterContext(patch.object(sandbox, "run"))
        self.guest.return_value = dict(exit_code=0, stdout="2", stderr="", files={"x.txt": "2"}, sandbox="test")

    def role(self, replies, **fields):
        calls = iter(replies)
        return auto.specialist(dict(self.plan, **fields), {}, "", {}, self.settings, "Produce a file", [],
                               Event(), self.log.append, lambda *args: next(calls), True)

    def test_conflicting_siblings_rejected_matching_inputs_allowed(self):
        a = auto.Result("x", workspace={"file": "one"})
        b = auto.Result("y", workspace={"file": "two"})
        self.assertEqual(auto.merge_files({}, {"a": a, "b": a}), {"file": "one"})
        self.assertEqual(auto.merge_files({"file": "old"}, {"a": a}), {"file": "one"})
        with self.assertRaisesRegex(ProviderError, "upstream"):
            auto.merge_files({}, {"a": a, "b": b})

    def test_reviewer_recovers_from_self_delegation_using_current_file(self):
        replies = iter([json.dumps(dict(answer="stale", delegate=dict(name="reviewer", task="Repeat"))),
                        json.dumps(dict(tool="read_file", arguments=dict(name="updated.txt"))),
                        json.dumps(dict(answer="25"))])
        packets = []

        def respond(role, messages):
            packets.append(messages)
            return next(replies)

        result = auto.specialist(dict(name="reviewer", task="Check updated.txt"), {"writer": "25"},
                                 "old total 20", {"updated.txt": "25"}, dict(self.settings, retries=1),
                                 "Have the writer run code", [dict(role="assistant", content="stale result")],
                                 Event(), lambda _: None, respond, True, {"writer": [], "reviewer": ["writer"]})
        self.assertEqual(result.text, "25")
        self.assertIsNone(result.child)
        self.assertNotIn("delegate", str(packets[1].schema))
        self.assertNotIn("stale result", str(packets))
        self.assertNotIn("old total", str(packets))
        self.assertNotIn("Have the writer", str(packets))
        self.assertEqual(json.loads(result.files["activity.json"])[0]["result"], {"text": "25"})
        self.guest.assert_not_called()

    def test_corrected_answer_uses_changed_files_without_repeating_code(self):
        packets = []
        replies = iter([self.run, "invalid", self.done])

        def respond(role, messages):
            packets.append(messages)
            return next(replies)

        auto.specialist(self.plan, {}, "", {}, dict(self.settings, retries=1), "Generate x", [], Event(),
                        lambda _: None, respond, True)
        self.guest.assert_called_once()
        self.assertEqual(json.loads(packets[1][-1]["content"])["observations"][0]["changed_files"],
                         {"x.txt": "2"})
        self.assertEqual(set(packets[-1].schema["properties"]), {"answer", "memory"})

    def test_synthesis_prefers_bounded_file_evidence_to_unverified_claims(self):
        upstream = {"reviewer": auto.Result("Wrong", workspace={"adjusted.txt": "25", "original.txt": "20"})}
        packets = []

        def respond(role, messages):
            packets.append(json.loads(messages[-1]["content"]))
            return "25"

        result = auto.synthesize({"reviewer": "Wrong"}, "Report adjusted.txt", [], respond, True,
                                 ["reviewer"], upstream)
        self.assertEqual(result.text, "25")
        self.assertEqual(packets[0]["committed_files"][0],
                         dict(role="reviewer", file="adjusted.txt", content="25", truncated=False))
        large = {str(i): auto.Result("x", workspace={"a": "x" * 1024, "b": "x" * 1024}) for i in range(8)}
        preview = auto._previews(large, "Report b")
        self.assertEqual(preview[0]["file"], "b")
        self.assertTrue(preview[0]["truncated"])
        self.assertLessEqual(len(auto._json(preview).encode()), 4096)

    def test_guest_cannot_forge_public_record(self):
        self.log = []
        host = auto.Tools(self.settings, {}, "", self.fail, Event(), self.log.append)
        for path in ("activity.json", "assignment.json", "step-01.py", "step-08.stderr.txt"):
            self.assertIn("error", host.call("write_file", dict(name=path, text="guest")))
            self.guest.return_value["files"] = {path: "guest"}
            with self.assertRaisesRegex(ProviderError, "reserved"):
                self.role([self.run, self.done])

    def test_selected_tool_required_before_answer(self):
        self.log = []
        with self.assertRaises(ProviderError):
            self.role([self.done])
        self.guest.assert_not_called()
        packet = self.role([self.run, self.done])
        self.assertEqual(packet.files["x.txt"], "2")
        self.assertEqual(packet.files["step-01.py"], "print(2)")
        self.assertEqual(json.loads(packet.files["activity.json"])[0]["result"]["exit_code"], 0)

    def test_failure_only_routes_to_explicit_recovery(self):
        self.log = []
        self.guest.return_value["exit_code"] = 1
        for mode in ("always", "success", "failure"):
            done = json.dumps(dict(answer="Succeeded", delegate=dict(name="helper", task="Fix", when=mode)))
            result = self.role([self.run, done], tool="text")
            self.assertIn("exit code 1", result.text)
            self.assertNotIn("Succeeded", result.text)
            self.assertEqual(result.failed, mode != "failure")
            self.assertEqual(bool(result.child), mode == "failure")

    def test_ask_parent_preserves_provider_error(self):
        def blocked(_):
            raise ProviderError("Turn budget reached.")
        host = auto.Tools(self.settings, {}, "", blocked, Event(), self.fail_if_unexpected)
        with self.assertRaisesRegex(ProviderError, "budget"):
            host.call("ask_parent", {"question": "Which format?"})

    def fail_if_unexpected(self, line):
        self.assertEqual(line, "MCP ask_parent")

    def test_structured_plan_cannot_attach_an_unapproved_tool(self):
        text = json.dumps(dict(agents=[self.plan]))
        self.assertEqual(_plan(text, 2, "", ["run_python"]), [self.plan])
        for tools in ([], ["read_file"], ["run_shell"]):
            with self.assertRaises(InvalidPlan):
                _plan(text, 2, "", tools)
        schema = auto.action_schema(self.settings, False, required="run_shell")
        self.assertEqual(schema["properties"]["tool"]["enum"], ["run_shell"])

    def test_structured_decoding_only_for_exact_operator_endpoint(self):
        url = CONNECTION["endpoint"]
        with patch.dict("os.environ", PAM_CHAT_STRUCTURED="true", PAM_CHAT_PRIVATE_ENDPOINT=url):
            for endpoint in (url, url.replace("model.", "other.")):
                client = Provider(endpoint, "test-model")
                with patch.object(client, "_request", return_value=json.dumps({"agents": [self.plan]})) as request:
                    client.plan("Make a file", [], 2, autonomous=True, code=True)
                    payload = json.loads(request.call_args.args[0])
                    self.assertEqual("response_format" in payload, endpoint == url)


class TurnGuards(ConversationHarness):
    def test_disabled_sandbox_rejects_before_charge(self):
        with patch.object(sandbox, "available", return_value=True):
            self.api("connect", **CONNECTION, autonomous=True, code=True)
        with patch.object(sandbox, "available", return_value=False), self.assertRaises(model.Rejected):
            self.api("send", **FIRST)
        self.assertFalse(self.queued)
        self.assertEqual(self.complete.call_count, 1)
