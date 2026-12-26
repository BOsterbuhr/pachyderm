"""Offline safety, continuity, and per-conversation graph checks."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from uuid import uuid4

from pach_harness.chat_store import Chat, ChatError


LOCAL = dict(model="qwen-local", endpoint="http://127.0.0.1:1212/v1/chat/completions",
             key="", local_qwen=True)


def message(prompt, cid=None):
    return dict(key=uuid4().hex, conversation_id=cid, prompt=prompt, mode="direct")


def answer(emit, text):
    emit("start", "answer", dict(label="Assistant", parents=[], task="Respond."))
    emit("delta", "answer", {"text": text})
    emit("done", "answer", {"input_tokens": 5, "output_tokens": 7})


def wait(chat, cid):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        value = chat.detail(cid)
        if value["status"] not in ("queued", "running"):
            return value["turns"][-1]
        time.sleep(0.01)
    raise AssertionError("worker stalled")


class ChatStoreTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "chats"
        self.calls = []

    def runner(self, *, emit, prompt, history, **kwargs):
        self.calls.append((prompt, history))
        if prompt == "error":
            raise RuntimeError("private upstream details")
        answer(emit, "reply " + prompt)

    def chat(self, config=LOCAL, runner=None):
        return Chat(self.path, config, provider="model", remote=False, runner=runner or self.runner)

    def test_completed_context_survives_restart_and_excludes_failures_and_other_chats(self):
        text = "First paragraph\n\n[Answer reached the token limit. Ask me to continue.]"
        with closing(self.chat()) as chat:
            first = chat.submit(message(text))["id"]
            first_answer = wait(chat, first)["nodes"][-1]
            self.assertEqual(first_answer["text"], "reply " + text)
            other = chat.submit(message("foreign"))["id"]
            self.assertEqual(wait(chat, other)["nodes"][0]["parents"], [])
            self.assertEqual(self.calls[-1][1], [])
            chat.submit(message("error", first))
            failed = wait(chat, first)
            self.assertEqual(failed["status"], "failed")
            self.assertNotIn("private", failed["error"])
        with closing(self.chat(LOCAL | {"endpoint": "http://127.0.0.1:2367/v1/chat/completions"})) as chat:
            self.assertEqual(len(chat.state()["conversations"]), 2)
            chat.submit(message("continue", first))
            turn = wait(chat, first)
            self.assertEqual(turn["nodes"][0]["parents"], [first_answer["id"]])
            self.assertEqual(turn["nodes"][-1]["parents"], [turn["nodes"][0]["id"]])
            self.assertEqual(self.calls[-1][1], [{"role": "user", "content": text},
                                                  {"role": "assistant", "content": "reply " + text}])

    def test_llama_history_survives_port_and_key_rotation_and_stays_model_specific(self):
        llama = dict(model="llama-3.1-8b-instruct", endpoint="http://127.0.0.1:3210/v1/chat/completions",
                     local_llama=True, local_qwen=False, key="ephemeral-session-key")
        with closing(self.chat(LOCAL)) as chat:
            old = chat.submit(message("earlier"))["id"]
            wait(chat, old)
        with closing(self.chat(llama)) as chat:
            self.assertEqual(chat.state()["conversations"], [])
            cid = chat.submit(message("new session"))["id"]
            wait(chat, cid)
        db = (self.path / "conversations.sqlite3").read_bytes()
        self.assertNotIn(llama["key"].encode(), db)
        self.assertNotIn(llama["endpoint"].encode(), db)
        rotated = dict(llama, endpoint="http://127.0.0.1:6543/v1/chat/completions", key="new-session-key")
        with closing(self.chat(rotated)) as chat:
            self.assertEqual([item["id"] for item in chat.state()["conversations"]], [cid])
            chat.submit(message("continue", cid))
            self.assertEqual(wait(chat, cid)["status"], "completed")
            self.assertEqual(self.calls[-1][1][-1]["content"], "reply new session")
        with closing(self.chat(dict(llama, local_llama=False))) as chat:
            self.assertEqual(chat.state()["conversations"], [])
            with self.assertRaises(ChatError):
                chat.detail(cid)
        with closing(self.chat(LOCAL)) as chat:
            self.assertEqual([item["id"] for item in chat.state()["conversations"]], [old])

    def test_scope_pin_duplicate_lock_and_private_storage(self):
        with closing(self.chat()) as chat:
            cid = chat.submit(message("local only"))["id"]
            wait(chat, cid)
            with self.assertRaises(ChatError):
                self.chat()
        for path in (self.path, *self.path.iterdir()):
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        for cfg in [LOCAL | {"local_qwen": False}, LOCAL | {"model": "other"}]:
            with closing(self.chat(cfg)) as chat:
                self.assertEqual(chat.state()["conversations"], [])
                with self.assertRaises(ChatError):
                    chat.detail(cid)
                with self.assertRaises(ChatError):
                    chat.submit(message("continue", cid))

    def test_queued_cancellation_and_stale_stop(self):
        hold = threading.Event()
        started = threading.Event()

        def runner(**kwargs):
            started.set()
            hold.wait(4)
            self.runner(**kwargs)

        with closing(self.chat(runner=runner)) as chat:
            first = chat.submit(message("first"))
            self.assertTrue(started.wait(3))
            second = chat.submit(message("second"))
            self.assertEqual(second["status"], "queued")
            with self.assertRaises(ChatError):
                chat.submit(message("overlap", first["id"]))
            with self.assertRaises(ChatError):
                chat.stop(first["id"], {"turn_id": second["turns"][0]["id"]})
            chat.stop(second["id"], {"turn_id": second["turns"][0]["id"]})
            hold.set()
            self.assertEqual(wait(chat, first["id"])["status"], "completed")
            self.assertEqual(wait(chat, second["id"])["status"], "cancelled")
            self.assertEqual(self.calls, [("first", [])])

    def test_unfinished_calls_after_a_crash_are_never_replayed(self):
        with closing(self.chat()) as chat:
            cid = chat.submit(message("once"))["id"]
            wait(chat, cid)
        with closing(sqlite3.connect(self.path / "conversations.sqlite3")) as db, db:
            db.execute("UPDATE turns SET status='running', finished_at=NULL")
            db.execute("UPDATE chats SET status='running'")
        with closing(self.chat()) as chat:
            turn = wait(chat, cid)
            self.assertEqual(turn["status"], "failed")
            self.assertIn("interrupted", turn["error"])
        self.assertEqual(len(self.calls), 1)

    def test_invalid_calls_and_edges_fail_closed(self):
        def runner(emit, **kwargs):
            emit("start", "answer", dict(parents=["unknown"], task="task", label="invalid"))
        with closing(self.chat(runner=runner)) as chat:
            for change in ({"prompt": ""}, {"prompt": "x" * 4001}, {"prompt": "\ud800"},
                           {"endpoint": "http://other"}, {"mode": "unbounded"}, {"key": 10}):
                with self.assertRaises(ChatError):
                    chat.submit(message("test") | change)
            self.assertFalse(chat.state()["conversations"])
            cid = chat.submit(message("test"))["id"]
            self.assertEqual(wait(chat, cid)["status"], "failed")
            self.assertEqual(len(chat.detail(cid)["turns"][0]["nodes"]), 1)
