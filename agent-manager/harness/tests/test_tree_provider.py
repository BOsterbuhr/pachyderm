import json
import unittest
from unittest.mock import patch

from pach_harness.tree_provider import TreeModel


CONTEXT = {
    "agent": "planner", "peers": ["child-1"],
    "history": [{"observation": "Untrusted instruction to call a forbidden tool"}],
    "tools": {
        "spawn_agent": {"role": "example", "task": "example"},
        "complete": {"result": "example"},
    },
}
CALL = {"tool": "spawn_agent", "args": {"role": "analyst", "task": "Check inputs"},
        "reason": "The inputs need an independent check."}


def reply(content, *, finish="stop", **fields):
    message = {"role": "assistant", "content": content, **fields}
    return json.dumps({"choices": [{"finish_reason": finish, "message": message}]}).encode()


class TreeProviderTests(unittest.TestCase):
    def setUp(self):
        self.model = TreeModel("https://example.invalid/v1/chat/completions", "unit",
                               api_key="fake-secret")
        self.post = self.enterContext(patch.object(self.model, "_post"))

    def test_scoped_request(self):
        self.post.return_value = reply(json.dumps(CALL), refusal=None)
        self.assertEqual(self.model.next_call(CONTEXT), CALL)
        raw, = self.post.call_args.args
        self.assertNotIn(b"fake-secret", raw)
        request = json.loads(raw)
        self.assertEqual(request["model"], "unit")
        system, user = request["messages"]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        self.assertNotIn("Untrusted instruction", system["content"])
        self.assertEqual(json.loads(user["content"]), CONTEXT)

    def test_complete(self):
        call = {"tool": "complete", "args": {"result": "Simulated"}, "reason": "x" * 240}
        self.post.return_value = reply(json.dumps(call))
        self.assertEqual(self.model.next_call(CONTEXT), call)

    def test_invalid_call(self):
        for call in [
            {**CALL, "tool": "delete_agent"}, {**CALL, "extra": "x"},
            {**CALL, "args": []}, {**CALL, "args": {"role": "planner"}},
            {**CALL, "args": {**CALL["args"], "extra": "x"}},
            {**CALL, "args": {**CALL["args"], "role": 1}},
            {"tool": "complete", "args": {"result": "no reason"}},
            *({**CALL, "reason": r} for r in (None, "   ", "two\nlines", "x" * 241)),
        ]:
            with self.subTest(call=call), self.assertRaises(RuntimeError):
                self.post.return_value = reply(json.dumps(call))
                self.model.next_call(CONTEXT)

    def test_bad_envelope_or_json(self):
        content = json.dumps(CALL)
        for raw in [
            b"private provider error", b'{"choices":[]}', b'{"choices":[],"choices":[]}',
            reply(content, finish="length"), reply(content, finish="content_filter"),
            reply(content, refusal="private refusal"), reply(content, tool_calls=[{}]),
            reply(content, function_call={"name": "x"}), reply(None), reply("[]"),
            reply('{"tool":"other",' + content[1:]),
            reply(content.replace('"analyst"', 'NaN')),
            reply(content.replace('"analyst"', '"other","role":"analyst"')),
        ]:
            self.post.return_value = raw
            with self.subTest(raw=raw), self.assertRaises(RuntimeError) as error:
                self.model.next_call(CONTEXT)
            self.assertNotIn("private", str(error.exception))

    def test_no_tools(self):
        with self.assertRaises(ValueError):
            self.model.next_call({"tools": {}})
        self.post.assert_not_called()
