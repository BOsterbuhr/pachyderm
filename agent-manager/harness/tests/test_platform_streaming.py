"""Public Chat Completions streaming over an in-memory TLS fixture."""
from http.client import HTTPResponse
from io import BufferedReader, BytesIO
import json
from threading import Event
import unittest
from unittest.mock import Mock, patch

from pach_harness import platform_provider as provider


KEY = "synthetic-provider-key"
COUNTS = dict(prompt_tokens=28, completion_tokens=4, total_tokens=32)
DONE = b"data: [DONE]\n\n"


def event(**fields):
    return b"data: " + json.dumps(fields, ensure_ascii=False).encode() + b"\n\n"


def fragment(content=None, *, finish=None, index=0, **delta):
    return event(choices=[dict(index=index, delta=dict(content=content, **delta), finish_reason=finish)])


def response(text="hello", usage=COUNTS, reason="stop"):
    return json.dumps(dict(choices=[dict(message=dict(role="assistant", content=text), finish_reason=reason)],
                           usage=usage)).encode()


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.cancel = Event()
        self.deltas, self.usage = [], []
        self.client = provider.Provider("https://example.invalid/chat/completions", "local", KEY)
        self.client = self.client.for_role("assistant", {}, self.cancel)
        self.client.on_delta = self.deltas.append
        self.client.on_usage = lambda *counts: self.usage.append(counts)
        self.enterContext(patch.object(provider.ssl, "create_default_context"))
        self.enterContext(patch.object(provider, "_connect"))
        self.conn = self.enterContext(patch.object(provider, "HTTPSConnection")).return_value
        self.reply = self.conn.getresponse.return_value.__enter__.return_value
        self.reply.status = 200

    def read(self, raw, mime="text/event-stream"):
        self.conn.request.reset_mock()
        self.reply.headers.get_content_type.return_value = mime
        source = BytesIO(raw)
        self.reply.read.side_effect = source.read
        self.reply.readline.side_effect = source.readline
        return self.client._complete([dict(role="user", content="Give the result")], 32)

    def test_text_arrives_before_done_without_reasoning_or_repeated_usage(self):
        first = (b": keep-alive\r\n\r\nevent: message\nid: 1\n" +
                 fragment(role="assistant", reasoning_content="private") + fragment("It "))
        last = (fragment("works 🌾", reasoning="private") + fragment(finish="stop") +
                event(choices=[], usage=COUNTS) + DONE)
        running = BytesIO(first + last)

        def readline(limit):
            if running.tell() == len(first):
                self.assertEqual(self.deltas, ["It "])
                self.assertFalse(self.usage)
            return running.readline(limit)

        self.reply.headers.get_content_type.return_value = "text/event-stream"
        self.reply.readline.side_effect = readline
        self.assertEqual(self.client._complete([], 32), "It works 🌾")
        self.assertEqual(self.deltas, ["It ", "works 🌾"])
        self.assertEqual(self.usage, [(28, 4)])
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path, headers["Accept"]), ("POST", "/chat/completions", "text/event-stream"))
        self.assertTrue(json.loads(body)["stream"])
        self.assertEqual(json.loads(body)["stream_options"], dict(include_usage=True))
        self.assertNotIn(KEY, body.decode())

    def test_network_chunks_do_not_define_token_or_character_boundaries(self):
        wire = (fragment("Café") + fragment(" ☕") + fragment(finish="stop") +
                event(choices=[], usage=COUNTS) + DONE)
        raw = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
               b"Content-Type: text/event-stream; charset=utf-8\r\n\r\n" +
               b"".join(b"1\r\n" + bytes([byte]) + b"\r\n" for byte in wire) + b"0\r\n\r\n")
        sock = Mock()
        sock.makefile.return_value = BufferedReader(BytesIO(raw))
        response = HTTPResponse(sock)
        response.begin()
        self.conn.getresponse.return_value = response
        self.assertEqual(self.client._complete([], 32), "Café ☕")
        self.assertEqual(self.deltas, ["Café", " ☕"])
        self.assertEqual(self.usage, [(28, 4)])

    def test_json_fallback_and_nonstreamed_usage_do_not_retry(self):
        for enabled in (True, False):
            self.deltas.clear()
            self.usage.clear()
            self.client.on_delta = self.deltas.append if enabled else None
            self.assertEqual(self.read(response(), "application/json"), "hello")
            self.conn.request.assert_called_once()
            body = json.loads(self.conn.request.call_args.args[2])
            self.assertEqual(body["stream"], enabled)
            self.assertEqual("stream_options" in body, enabled)
            self.assertEqual(self.deltas, ["hello"] if enabled else [])
            self.assertEqual(self.usage, [(28, 4)])

    def test_absent_or_inconsistent_counts_are_unknown(self):
        for usage in (None, {}, [], dict(COUNTS, completion_tokens=True), dict(COUNTS, prompt_tokens=-1),
                      dict(COUNTS, total_tokens=2), dict(prompt_tokens=1, completion_tokens=33)):
            self.assertEqual(self.read(response(usage=usage), "application/json"), "hello")
        self.assertEqual(self.read(fragment("ok", finish="stop") + DONE), "ok")
        self.assertFalse(self.usage)

    def test_token_limit_is_not_a_success_even_with_final_usage(self):
        for raw, mime in ((fragment("short", finish="length") + event(choices=[], usage=COUNTS) + DONE,
                           "text/event-stream"), (response(reason="length"), "application/json")):
            self.usage.clear()
            with self.assertRaisesRegex(provider.ProviderError, "token limit"):
                self.read(raw, mime)
            self.assertEqual(self.usage, [(28, 4)])
            self.assertFalse(self.deltas)

    def test_split_credential_and_inline_reasoning_never_reach_preview(self):
        for pieces in (list(KEY), [KEY[:5], KEY[5:]], ["<thi", "nk>internal"], ["<|cha", "nnel|>analysis"]):
            self.deltas.clear()
            raw = fragment("public ") + b"".join(map(fragment, pieces)) + fragment(finish="stop") + DONE
            with self.assertRaises(provider.ProviderError) as caught:
                self.read(raw)
            self.assertEqual(self.deltas, ["public "])
            self.assertNotIn(KEY, str(caught.exception))
        clean = KEY[:-1]
        self.deltas.clear()
        self.assertEqual(self.read(fragment(clean) + fragment(finish="stop") + DONE), clean)
        self.assertEqual(self.deltas, [clean])

    def test_internal_replanning_is_never_previewed(self):
        for marker in ("{", "```json\n{"):
            raw = fragment("\n") + fragment(marker) + fragment('"delegate": {}}') + fragment(finish="stop")
            self.assertIn("delegate", self.read(raw + DONE))
            self.assertFalse(self.deltas)

    def test_malformed_truncated_and_non_text_frames_fail_closed_without_replay(self):
        for raw in (b"data: not-json\n\n", event(error=KEY), event(choices=[{}, {}]),
                    b'data: {"choices":[],"choices":[]}\n\n', b"data: " + b" " * provider._LIMIT,
                    fragment("x" * 12001), fragment("bad\x00text"), fragment(content=3), fragment(role="tool"),
                    fragment("private", tool_calls=[{}]), fragment("private", function_call={"x": True}),
                    fragment(index=1), fragment(finish="tool_calls"), fragment(finish="stop"),
                    fragment("hidden", finish="stop") + fragment("second")):
            with self.assertRaises(provider.ProviderError) as caught:
                self.read(raw + DONE)
            self.assertNotIn(KEY, str(caught.exception))
            self.conn.request.assert_called_once()
            self.assertFalse(self.deltas)
            self.assertFalse(self.usage)
        with self.assertRaises(provider.ProviderError):
            self.read(fragment("partial") + fragment(finish="stop") + event(choices=[], usage=COUNTS))
        self.assertFalse(self.usage)

    def test_cancellation_stops_delivery_midstream(self):
        def receive(part):
            self.deltas.append(part)
            self.cancel.set()

        self.client.on_delta = receive
        with self.assertRaises(provider.ProviderError):
            self.read(fragment("first") + fragment("late") + fragment(finish="stop") +
                      event(choices=[], usage=COUNTS) + DONE)
        self.assertEqual(self.deltas, ["first"])
        self.assertFalse(self.usage)
        self.conn.request.assert_called_once()
