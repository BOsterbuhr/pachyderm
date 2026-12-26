"""In-memory Chat Completions streams. No credentials or provider required."""
from email.message import Message
from io import BytesIO
import json
import threading
import unittest
from unittest.mock import Mock, patch

from pach_harness import studio_model as studio


_LOCAL = dict(local_url="http://127.0.0.1:12543/v1/chat/completions", local_model="qwen-local")
_ASTRA = dict(astra_url="https://api.example.invalid/v1/chat/completions",
              astra_key="fixture-only", astra_model="gpt-6.3-astra")
_DEF = dict(model="local", instructions="Read and summarize.", objective="Give two recommendations.",
            tools=[], sandbox="restricted", max_tokens=384)


def event(**fields):
    return b"data: " + json.dumps(fields).encode() + b"\n\n"


def choice(*, finish=None, **delta):
    return event(choices=[dict(index=0, delta=delta, finish_reason=finish)])


def stream(text="Response", finish="stop", tokens=3):
    return (b": keep-alive\n\n" + choice(role="assistant", content="")
            + choice(reasoning_content="hidden fragment")
            + choice(content=text[:2]) + choice(content=text[2:])
            + choice(finish=finish) +
            event(choices=[], usage=dict(prompt_tokens=45, completion_tokens=tokens)) +
            b"data: [DONE]\n\n")


class Response(BytesIO):
    def __init__(self, raw, status=200):
        super().__init__(raw)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "text/event-stream; charset=utf-8"


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.local = self.enterContext(patch.object(studio.http.client, "HTTPConnection"))
        self.remote = self.enterContext(patch.object(studio.http.client, "HTTPSConnection"))
        self.events = []

    def generate(self, definition=_DEF, context="", config=_LOCAL, check=lambda: None, emit=None):
        return studio.generate(definition, context, emit or (lambda *row: self.events.append(row)), check,
                               config=config)

    def test_streamed_specialist_passes_only_public_notes_to_root(self):
        conn = self.local.return_value
        conn.getresponse.side_effect = [Response(stream("Review 📝")), Response(stream("Final."))]
        answer = self.generate(dict(_DEF, tools=["delegate", "read"], sandbox="isolated",
                                    endpoint="https://untrusted.invalid"), "X" * 2900,
                               config={**_LOCAL, **_ASTRA})
        self.assertEqual(answer, "Final.")
        self.assertIn("2,800", self.events[0][2])
        self.assertEqual([row[:3] for row in self.events if row[1] == "result"],
                         [("specialist", "result", "Review 📝"), ("root", "result", "Final.")])
        self.assertEqual([r[2] for r in self.events if r[:2] == ("root", "output")], ["Fi", "nal."])
        self.assertNotIn("hidden fragment", str(self.events))
        self.assertEqual(sum(row[3]["output_tokens"] for row in self.events if row[1] == "usage"), 6)
        for index, call in enumerate(conn.request.call_args_list):
            method, path, body, headers = call.args
            self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
            self.assertNotIn("Authorization", headers)
            payload = json.loads(body)
            self.assertEqual(payload["model"], "qwen-local")
            self.assertEqual(payload["max_tokens"], (128, 256)[index])
            self.assertEqual(payload["stream_options"], {"include_usage": True})
            self.assertNotIn("tools", payload)
            self.assertNotIn("hidden fragment", str(payload))
            task = json.loads(payload["messages"][1]["content"])
            self.assertEqual(task["reference_material"], "X" * 2800)
            self.assertEqual(task.get("specialist_notes"), (None, "Review 📝")[index])
        self.remote.assert_not_called()

    def test_https_only_and_no_secret_in_prompts_or_timeline(self):
        definition = dict(_DEF, model="astra")
        for uri in ("http://127.0.0.1/model", "https://test.invalid/path?q=x", "https://user@test.invalid"):
            with self.assertRaises(studio.ModelError):
                self.generate(definition, config=dict(_ASTRA, astra_url=uri))
        self.remote.assert_not_called()
        self.local.assert_not_called()
        self.remote.return_value.getresponse.return_value = Response(stream())
        self.assertEqual(self.generate(definition, config=_ASTRA), "Response")
        _, _, body, headers = self.remote.return_value.request.call_args.args
        self.assertEqual(headers["Authorization"], "Bearer fixture-only")
        self.assertNotIn(b"fixture-only", body)
        self.assertNotIn("fixture-only", str(self.events))
        self.assertEqual(json.loads(body)["max_completion_tokens"], 384)
        self.assertIsNone(next(row[3]["cost_usd"] for row in self.events if row[1] == "usage"))

    def test_server_errors_do_not_leak_or_retry(self):
        for status in (302, 400, 401, 429, 500):
            with self.subTest(status=status):
                conn = self.remote.return_value
                conn.reset_mock()
                conn.getresponse.return_value = Response(b"sensitive diagnostics", status)
                with self.assertRaises(studio.ModelError) as caught:
                    self.generate(dict(_DEF, model="astra"), config=_ASTRA)
                self.assertNotIn("sensitive", str(caught.exception))
                if status == 429:
                    self.assertIn("credits", str(caught.exception))
                conn.request.assert_called_once()
        self.assertNotIn("sensitive", str(self.events))
        self.local.assert_not_called()

    def test_stop_on_invalid_stream_no_final_result(self):
        for raw in (b"", stream().split(b"data: [DONE]")[0], stream(" "), stream(tokens=True),
                    stream(tokens=385), choice(content="X" * 66000), choice(tool_calls=[{}]),
                    choice(function_call={"name": "tool"}), choice(role="user"), choice(refusal="no"),
                    b"data: " + b"x" * studio._MAX_LINE + b"\n", b'data: {"choices":[],"choices":[]}\n',
                    choice(finish="stop") + b"data: [DONE]\n", event(error="secret detail")):
            with self.subTest(size=len(raw)):
                self.local.return_value.getresponse.return_value = Response(raw)
                with self.assertRaises(studio.ModelError):
                    self.generate()
        self.assertFalse(any(r[1] == "result" for r in self.events))
        self.assertNotIn("secret detail", str(self.events))

    def test_budget_error_retains_partial_output_without_committing_a_result(self):
        self.local.return_value.getresponse.return_value = Response(stream("Part", "length", tokens=384))
        with self.assertRaisesRegex(studio.ModelError, "budget"):
            self.generate()
        self.assertEqual("".join(r[2] for r in self.events if r[1] == "output"), "Part")
        self.assertEqual(self.events[-1][1], "usage")
        self.assertEqual(self.events[-1][3]["output_tokens"], 384)

    def test_cancel_during_first_token_shuts_down_pending_request(self):
        waiting, released = threading.Event(), threading.Event()

        def stalled():
            waiting.set()
            if not released.wait(timeout=3):
                raise TimeoutError
            return Response(stream())

        conn = self.local.return_value
        conn.getresponse.side_effect = stalled
        conn.sock.shutdown.side_effect = lambda _: released.set()

        def check():
            if waiting.is_set():
                raise InterruptedError("cancelled")

        with self.assertRaises(InterruptedError):
            self.generate(check=check)
        self.assertTrue(released.is_set())
        self.assertFalse(any(r[1] == "output" for r in self.events))
        conn.close.assert_called_once()

    def test_pause_and_resume_before_next_chunk(self):
        self.local.return_value.getresponse.return_value = Response(stream("1234567"))
        paused, resume = threading.Event(), threading.Event()
        task = Mock(side_effect=lambda: self.generate(check=check))

        def check():
            if any(row[1] == "output" for row in self.events):
                paused.set()
                resume.wait(timeout=3)

        worker = threading.Thread(target=task)
        worker.start()
        try:
            self.assertTrue(paused.wait(timeout=2))
            self.assertEqual([(r[1], r[2]) for r in self.events[1:]], [("output", "12")])
        finally:
            resume.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.events[-1][1:3], ("result", "1234567"))

    def test_invalid_scope_rejected_before_model_contact(self):
        for definition, source in ((dict(_DEF, model="other"), ""), (_DEF, "unauthorized file"),
                                   (dict(_DEF, tools=["publish"]), ""), (dict(_DEF, tools=["shell"]), ""),
                                   (dict(_DEF, tools=["delegate"], max_tokens=128), "")):
            with self.assertRaises(studio.ModelError):
                self.generate(definition, source)
        self.local.assert_not_called()
        self.remote.assert_not_called()

    def test_demo_is_explicit_and_deterministic(self):
        definition = dict(_DEF, model="demo", tools=["read", "delegate"], sandbox="isolated")
        with patch.object(studio.time, "sleep"):
            first = self.generate(definition, "A sample\nfile")
            self.assertEqual(self.generate(definition, "A sample\nfile"), first)
        self.assertIn("Demo run. Reference has 3 words on 2 lines.", first)
        self.assertTrue(all(row[3]["estimated"] for row in self.events if row[1] == "usage"))
        self.local.assert_not_called()
        self.remote.assert_not_called()
