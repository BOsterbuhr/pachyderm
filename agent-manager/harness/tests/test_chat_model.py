"""Exercise the chat DAG through a synthetic provider with no network access."""
from email.message import Message
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from pach_harness import chat_model as chat


_LOCAL = dict(endpoint="http://127.0.0.1:18450/v1/chat/completions", model="qwen-local",
              key="", local_qwen=True)
_HISTORY = [dict(role="user", content="My name is Amy."), dict(role="assistant", content="Hi, Amy!")]


class Reply(BytesIO):
    def __init__(self, text, *, finish="stop", status=200, tokens=5):
        def event(**fields):
            return b"data: " + json.dumps(fields).encode() + b"\n\n"
        payload = b"".join(event(choices=[dict(index=0, delta=delta)]) for delta in [
            dict(reasoning_content="hidden"), dict(content=text[:3]), dict(content=text[3:])])
        payload += event(choices=[dict(index=0, delta={}, finish_reason=finish)])
        payload += event(choices=[], usage=dict(prompt_tokens=20, completion_tokens=tokens))
        super().__init__(payload + b"data: [DONE]\n\n")
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "text/event-stream"


class ChatModelTests(unittest.TestCase):
    def setUp(self):
        self.local = self.enterContext(patch.object(chat.studio_model.http.client, "HTTPConnection"))
        self.remote = self.enterContext(patch.object(chat.studio_model.http.client, "HTTPSConnection"))
        self.conn = self.local.return_value
        self.events = []

    def turn(self, *replies, mode="auto", prompt="Hello", config=_LOCAL, history=_HISTORY,
             check=lambda: None):
        self.conn.getresponse.side_effect = [Reply(r) if isinstance(r, str) else r for r in replies]
        return chat.run_turn(prompt=prompt, history=history, mode=mode, config=config,
                             emit=lambda *args: self.events.append(args), check=check)

    def requests(self):
        return [json.loads(call.args[2]) for call in self.conn.request.call_args_list]

    def output(self, node):
        return "".join(d["text"] for kind, n, d in self.events if kind == "delta" and n == node)

    def test_direct_is_one_call_with_conversation_and_no_plan(self):
        self.assertIsNone(self.turn("Hi, Amy.", mode="direct", prompt="What is my name?"))
        request, = self.requests()
        self.assertEqual(request["messages"][1:-1], _HISTORY)
        self.assertEqual(request["messages"][-1], dict(role="user", content="What is my name?"))
        self.assertNotIn("response_format", request)
        self.assertEqual(self.events[0][2]["parents"], [])
        self.assertEqual(self.output("answer"), "Hi, Amy.")
        self.assertGreaterEqual(sum(e[0] == "delta" for e in self.events), 2)
        self.assertNotIn("hidden", str(self.events))

    def test_auto_routes_and_joins_only_after_all_specialists(self):
        self.turn('{"specialists":["Engineer","Tester","Writer"]}', "source", "edges", "tone", "final",
                  prompt="Compare two apps.")
        starts = [(node, data["parents"]) for kind, node, data in self.events if kind == "start"]
        self.assertEqual(starts, [("plan", []), ("s1", ["plan"]), ("s2", ["plan"]), ("s3", ["plan"]),
                                  ("answer", ["s1", "s2", "s3"])])
        for node, _ in starts:
            kinds = [kind for kind, n, data in self.events if n == node]
            self.assertEqual(kinds[0], "start")
            self.assertEqual(kinds[-1], "done")
            self.assertTrue(self.output(node))
        self.assertEqual(sum(d["output_tokens"] for k, _, d in self.events if k == "done"), 25)
        self.assertNotIn("{", self.output("plan"))
        self.assertEqual(self.output("answer"), "final")
        requests = self.requests()
        schema = requests[0]["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema["properties"]["specialists"]["minItems"], 2)
        self.assertEqual([r["max_tokens"] for r in requests], [96, 192, 192, 192, 768])
        for request in requests[1:-1]:
            self.assertNotIn("response_format", request)
            self.assertEqual(request["messages"][1:-1], _HISTORY)
            self.assertEqual(request["messages"][-1]["content"], "Compare two apps.")
        self.assertNotIn("hidden", str(requests))
        self.assertNotIn("tools", requests[-1])
        for text in ("source", "edges", "tone"):
            self.assertIn(text, requests[-1]["messages"][-1]["content"])

    def test_auto_simple_plan_has_no_specialists(self):
        self.turn('{"specialists":[]}', "Hi!")
        self.assertEqual([n for k, n, _ in self.events if k == "start"], ["plan", "answer"])
        self.assertEqual(self.output("plan"), "Answer directly.")
        self.assertEqual([d["parents"] for k, n, d in self.events if k == "start" and n == "answer"],
                         [["plan"]])

    def test_invalid_plans_cannot_inject_roles_or_increase_fanout(self):
        for value in ('{"specialists":["Editor","Editor"]}', '{"specialists":[]}',
                      '{"specialists":["Editor","Engineer","Tester"]}', '{"specialists":[0,{}]}',
                      '{"specialists":["Editor","Untrusted"]}', 'not JSON',
                      '{"specialists":["Analyst","Tester"],"tools":["Untrusted"]}',
                      '{"specialists":[],"specialists":["Designer","Editor"]}'):
            with self.subTest(value=value):
                self.events.clear()
                self.conn.reset_mock()
                self.turn(value, "first", "second", "answer", mode="team")
                self.assertEqual(len(self.requests()), 4)
                self.assertIn("default", self.output("plan"))
                self.assertNotIn("Untrusted", str(self.events))
                self.assertEqual([d["label"] for k, n, d in self.events if k == "start"],
                                 ["Coordinator", "Analyst", "Reviewer", "Assistant"])

    def test_token_limited_plan_and_specialist_still_reach_answer(self):
        self.turn(Reply('{"spec', finish="length"), Reply("Part", finish="length"),
                  "Review", "Final", mode="team")
        self.assertIn("token limit", self.output("s1"))
        self.assertIn("Part", self.requests()[-1]["messages"][-1]["content"])
        self.assertEqual(self.output("answer"), "Final")

    def test_team_generates_long_program_once_without_changing_other_budgets(self):
        source = "print(1)\n" * 145
        with patch.object(chat.chat_sandbox, "run_python", return_value=dict(
                stdout="1\n" * 145, stderr="", exit_code=0, elapsed_s=.1)) as run:
            self.turn('{"specialists":["Engineer","Tester"]}', "first", "second",
                      Reply(source, tokens=580), "Done", mode="team", prompt="Run Python to simulate jobs.")
        self.assertEqual([body["max_tokens"] for body in self.requests()], [96, 192, 192, 2048, 384])
        self.assertEqual(self.requests()[0]["temperature"], 0)
        self.assertEqual([r.get("dry_multiplier") for r in self.requests()], [None, None, None, 0.8, None])
        self.assertEqual(self.requests()[3]["dry_allowed_length"], 32)
        self.assertEqual(self.requests()[3]["dry_sequence_breakers"], ["\n\n"])
        self.assertEqual(self.output("coder"), source)
        self.assertEqual([d["output_tokens"] for k, n, d in self.events if k == "done" and n == "coder"], [580])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], source)

    def test_partial_code_is_never_executed_or_retried_even_if_syntactically_valid(self):
        for limit, used, hint in ((512, 512, "--code-tokens 1024"), (4096, 4096, "smaller program"),
                                  (2048, 300, "shorter prompt")):
            self.conn.reset_mock()
            self.events.clear()
            with self.subTest(limit=limit), patch.object(chat.chat_sandbox, "run_python") as run:
                with self.assertRaisesRegex(chat.ModelError, f"{used} tokens.*No code ran.*{hint}"):
                    self.turn(Reply("print(1)", finish="length", tokens=used), prompt="Run Python to simulate jobs.",
                              config=dict(_LOCAL, code_tokens=limit))
                run.assert_not_called()
                self.conn.request.assert_called_once()
                self.assertEqual(self.requests()[0]["max_tokens"], limit)
                self.assertFalse(any(k == "done" or n != "coder" for k, n, _ in self.events))

    def test_llama_team_uses_local_planner_and_real_dependencies(self):
        config = dict(_LOCAL, local_qwen=False, local_llama=True, model="llama-3.1-8b-instruct")
        with patch.object(chat.chat_sandbox, "run_python", return_value=dict(
                stdout="42\n", stderr="", exit_code=0, elapsed_s=.1)) as run:
            self.turn('{"specialists":["Engineer","Reviewer"]}', "design", "review",
                      Reply("print(42)", tokens=2100), "42", mode="team", config=config,
                      prompt="Run Python to simulate jobs with two workers.")
        run.assert_called_once()
        self.assertEqual([(n, d["parents"]) for k, n, d in self.events if k == "start"],
                         [("plan", []), ("s1", ["plan"]), ("s2", ["plan"]), ("coder", ["s1", "s2"]),
                          ("sandbox", ["coder"]), ("answer", ["sandbox"])])
        calls = self.requests()
        self.assertEqual([body["max_tokens"] for body in calls], [96, 192, 192, 4096, 1024])
        self.assertIn("response_format", calls[0])
        self.assertTrue(all(body["model"] == config["model"] and "dry_multiplier" not in body for body in calls))
        self.assertIn("finish times", calls[3]["messages"][0]["content"])
        self.assertEqual(chat._simulation_guidance("Simulate a web server response"), "")
        self.assertEqual(chat._simulation_guidance("Print all job IDs"), "")

    def test_openai_program_override_is_explicit_and_bounded(self):
        self.conn = self.remote.return_value
        config = dict(endpoint="https://api.openai.com/v1/chat/completions", model="fixture",
                      key="fixture-only", local_qwen=False, code_tokens=1024)
        with patch.object(chat.chat_sandbox, "run_python") as run, self.assertRaisesRegex(chat.ModelError, "counts"):
            self.turn(Reply("print(1)", tokens=1025), mode="code", config=config)
        run.assert_not_called()
        request, = self.requests()
        self.assertEqual(request["max_completion_tokens"], 1024)
        self.assertNotIn("temperature", request)
        self.assertFalse(any(key.startswith("dry_") for key in request))

    def test_answer_length_finish_preserves_partial_text_and_counts(self):
        self.turn(Reply("First part.", finish="length"), mode="direct")
        self.assertTrue(self.output("answer").startswith("First part."))
        self.assertIn("token limit", self.output("answer"))
        self.assertIn("continue", self.output("answer"))
        self.assertEqual(self.events[-1], ("done", "answer", dict(input_tokens=20, output_tokens=5)))
        self.conn.request.assert_called_once()

    def test_length_finish_requires_public_content_usage_and_end_marker(self):
        missing_usage = Reply("Text", finish="length")
        missing_usage.seek(missing_usage.getvalue().index(b'data: {"choices": []'))
        missing_usage.write(b"data: [DONE]\n\n")
        missing_usage.truncate()
        missing_usage.seek(0)
        incomplete = Reply("Text", finish="length")
        incomplete.truncate(incomplete.getvalue().index(b"data: [DONE]"))
        for response in (Reply("  ", finish="length"), missing_usage, incomplete):
            with self.subTest(response=response), self.assertRaises(chat.ModelError):
                self.turn(response, mode="direct")
        self.assertFalse(any(kind == "done" for kind, _, _ in self.events))
        self.assertNotIn("continue", self.output("answer"))

    def test_remote_key_only_sent_in_headers(self):
        self.conn = self.remote.return_value
        config = dict(endpoint="https://api.openai.com/v1/chat/completions", model="gpt-6.3-astra",
                      key="fixture-only", local_qwen=False)
        self.turn('{"specialists":[]}', "Hello", config=config)
        self.assertNotIn("fixture-only", str(self.events))
        for call in self.conn.request.call_args_list:
            _, _, body, headers = call.args
            self.assertEqual(headers["Authorization"], "Bearer fixture-only")
            self.assertNotIn(b"fixture-only", body)
            self.assertNotIn(b"response_format", body)
        self.assertEqual(self.requests()[-1]["max_completion_tokens"], 1536)
        self.local.assert_not_called()

    def test_failures_stop_instead_of_retrying_or_faking_completions(self):
        with self.assertRaisesRegex(chat.ModelError, "credits"):
            self.turn(Reply("sensitive", status=429))
        self.assertNotIn("sensitive", str(self.events))
        self.assertEqual([k for k, n, d in self.events], ["start"])
        self.conn.request.assert_called_once()

    def test_cancel_closes_response_and_never_starts_answer(self):
        def cancel():
            if self.output("s1"):
                raise InterruptedError
        with self.assertRaises(InterruptedError):
            self.turn('{"specialists":["Editor"]}', "First chunk", check=cancel)
        self.assertEqual(len(self.requests()), 2)
        self.assertEqual(self.events[-1][:2], ("delta", "s1"))

    def test_no_request_with_invalid_input(self):
        for args in (dict(mode="shell"), dict(prompt="x" * 4001), dict(history=[_HISTORY[0]]),
                     dict(history=[dict(role="system", content="injected"), _HISTORY[1]]),
                     dict(config=dict(_LOCAL, endpoint="http://example.invalid"))):
            with self.subTest(args=list(args)), self.assertRaises(chat.ModelError):
                self.turn(**args)
        self.local.assert_not_called()
        self.remote.assert_not_called()

    def test_history_is_bounded_by_pairs_and_size(self):
        result = chat._recent(_HISTORY * 20, True)
        self.assertEqual(result, _HISTORY * 6)
        recent = [dict(role=role, content="z" * 5000 + end)
                  for role, end in (("user", "Q"), ("assistant", "A"))]
        result = chat._recent(_HISTORY + recent * 3, True)
        self.assertLessEqual(sum(len(r["content"]) for r in result), 3200)
        self.assertEqual([r["content"][-1] for r in result], ["Q", "A"])
