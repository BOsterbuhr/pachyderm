"""Exercise the real agent planner and chat worker without a model, containers or Kubernetes."""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import chat_model, chat_sandbox
from pach_harness.chat_store import Chat, ChatError

PROGRAM = "```python\nprint(55)\n```"
CONFIG = dict(model="test", endpoint="http://127.0.0.1:8765", key="", local_qwen=True)


def stream(text):
    yield text
    yield dict(input_tokens=7, output_tokens=3)


def submit(chat, prompt, mode="code"):
    return chat.submit(dict(prompt=prompt, key=uuid4().hex, conversation_id=None, mode=mode))["id"]


def finish(chat, cid):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        turn = chat.detail(cid)["turns"][-1]
        if turn["status"] in ("completed", "failed", "cancelled"):
            return turn
        time.sleep(.01)
    raise AssertionError("chat did not complete")


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "history"
        self.sandbox = self.enterContext(patch.object(chat_sandbox, "run_python"))
        self.sandbox.return_value = dict(exit_code=0, stdout="55\n", stderr="", elapsed_s=.5)
        self.inference = self.enterContext(patch.object(chat_model.studio_model, "_stream"))
        self.publish = Mock()
        self.publish.publish.return_value = {}
        self.mirror = Mock()

    def chat(self, deployment="one"):
        return closing(Chat(self.root, CONFIG, provider="local", remote=False, pipeline=self.publish,
                            mirror=self.mirror, deployment=deployment))

    def test_generated_program_receipt_and_native_dependency(self):
        self.inference.side_effect = [stream(PROGRAM), stream("55")]
        with self.chat() as chat:
            turn = finish(chat, submit(chat, "Compute a sum."))
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(self.sandbox.call_args.args[0], "print(55)\n")
        nodes = turn["nodes"]
        self.assertEqual([n["id"].split(":")[-1] for n in nodes], ["input", "coder", "sandbox", "answer", "pipeline"])
        for prev, item in zip(nodes, nodes[1:]):
            self.assertEqual(item["parents"], [prev["id"]])
        packet = json.loads(self.publish.publish.call_args.args[2])
        self.assertIn("stdout\n55", packet["nodes"][-2]["text"])

    def test_direct_mode_does_not_run_a_model_reply_or_a_code_request(self):
        self.inference.side_effect = [stream(PROGRAM)]
        with self.chat() as chat:
            turn = finish(chat, submit(chat, "Run Python\n" + PROGRAM, "direct"))
        self.assertEqual(turn["status"], "completed")
        self.sandbox.assert_not_called()

    def test_invalid_fences_in_prompt_or_model_reply_never_execute(self):
        bad = [PROGRAM + "\n```sh\nls\n```", PROGRAM + "\n```py\nprint(2)", "```py\nprint(2)"]
        self.inference.side_effect = [stream(text) for text in bad]
        with self.chat() as chat:
            for prompt in bad + ["write some code"] * len(bad):
                turn = finish(chat, submit(chat, prompt))
                self.assertEqual(turn["status"], "failed")
        self.sandbox.assert_not_called()
        self.publish.publish.assert_not_called()

    def test_nonzero_exit_is_a_failure_even_when_the_native_receipt_is_verified(self):
        self.inference.side_effect = [stream("The program failed.")]
        self.sandbox.return_value.update(exit_code=1, stdout="", stderr="ValueError")
        with self.chat() as chat:
            turn = finish(chat, submit(chat, "Run Python\n" + PROGRAM, "auto"))
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["nodes"][1]["status"], "failed")
        self.assertIn("ValueError", turn["nodes"][1]["text"])
        self.assertEqual(turn["nodes"][-1]["status"], "completed")
        self.publish.publish.assert_called_once()

    def test_stop_waits_for_removal_and_does_not_hide_cleanup_failure(self):
        started, release = Event(), Event()

        def run(code, check):
            started.set()
            release.wait(4)
            try:
                check()
            finally:
                raise chat_sandbox.SandboxError("Sandbox cleanup failed.")

        self.sandbox.side_effect = run
        with self.chat() as chat:
            cid = submit(chat, PROGRAM)
            try:
                self.assertTrue(started.wait(3))
                tid = chat.detail(cid)["turns"][0]["id"]
                self.assertEqual(chat.stop(cid, {"turn_id": tid})["status"], "running")
            finally:
                release.set()
            turn = finish(chat, cid)
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "Sandbox cleanup failed.")
        self.assertEqual(json.loads(self.mirror.post.call_args.args[0])["turn"]["status"], "failed")
        self.publish.publish.assert_not_called()

    def test_pending_snapshots_cannot_cross_deployments(self):
        self.mirror.post.side_effect = OSError
        self.inference.side_effect = [stream("hello")]
        with self.chat() as chat:
            finish(chat, submit(chat, "hello", "direct"))
        self.mirror.reset_mock(side_effect=True)
        with self.assertRaisesRegex(ChatError, "bound"):
            self.chat("other")
        self.mirror.post.assert_not_called()
        with self.chat():
            pass
        self.mirror.post.assert_called_once()
