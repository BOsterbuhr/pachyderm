"""Exercise the real loopback chat handler without a browser, model or cluster."""
from contextlib import closing
from http.client import HTTPConnection
import json
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch

from pach_harness.chat_server import ChatHTTP
from pach_harness.chat_store import Chat


CID = "a" * 32
DETAIL = "/api/conversations/" + CID
TURN = dict(conversation_id=CID, prompt="Explain café traffic", mode="team", key="b" * 32)
STOP = dict(turn_id="c" * 32)


class LoopbackCase(unittest.TestCase):
    def start(self, chat):
        self.chat = chat
        self.server = self.enterContext(ChatHTTP(0, self.chat))
        self.host, self.port = self.server.server_address
        self.assertEqual(self.host, "127.0.0.1")
        self.authority = f"{self.host}:{self.port}"
        self.assertEqual(self.server.origin, "http://" + self.authority)
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, *, status=200, headers=None, extra=()):
        fields = {"Host": self.authority, "X-Pam-Chat": self.server.token}
        method = "GET" if body is None else "POST"
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            fields.update({"Content-Type": "application/json", "Content-Length": str(len(body)),
                           "Origin": self.server.origin, "Sec-Fetch-Site": "same-origin"})
        fields.update(headers or {})
        with closing(HTTPConnection(self.host, self.port, timeout=3)) as conn:
            conn.putrequest(method, path, skip_host=True)
            for key, value in [*fields.items(), *extra]:
                if value is not None:
                    conn.putheader(key, value)
            conn.endheaders(body)
            with conn.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status)
                self.assertEqual(response.headers.get_content_type(), "application/json")
                self.assertIn("no-store", response.getheader("Cache-Control", ""))
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                self.assertFalse(self.server.token.encode() in raw)
                data = json.loads(raw)
                if status != 200:
                    self.assertEqual(set(data), {"error"})
                    self.assertTrue(data["error"])
                return data


class ChatHTTPTests(LoopbackCase):
    def setUp(self):
        self.start(Mock(spec=["state", "detail", "submit", "stop"]))

    def test_submit_poll_live_graph_and_stop_address_the_same_conversation(self):
        self.chat.state.return_value = {"model": "local", "conversations": []}
        self.assertEqual(self.request("/api/state"), self.chat.state.return_value)
        self.chat.state.assert_called_once_with()
        self.chat.submit.return_value = {"id": CID, "status": "queued"}
        self.assertEqual(self.request("/api/turns", TURN), self.chat.submit.return_value)
        self.chat.submit.assert_called_once_with(TURN)
        node = dict(id=STOP["turn_id"] + ":answer", status="running", text="Partial")
        self.chat.detail.return_value = {"id": CID, "turns": [{"id": STOP["turn_id"], "nodes": [node]}]}
        self.assertEqual(self.request(DETAIL), self.chat.detail.return_value)
        self.chat.detail.assert_called_once_with(CID)
        self.chat.stop.return_value = {"id": CID, "status": "cancelled"}
        self.assertEqual(self.request(DETAIL + "/stop", STOP), self.chat.stop.return_value)
        self.chat.stop.assert_called_once_with(CID, STOP)

    def test_reject_missing_stale_or_ambiguous_authority_before_read_or_write(self):
        with ChatHTTP(0, self.chat) as other:
            stale = other.token
        for name, value in (("X-Pam-Chat", None), ("X-Pam-Chat", stale),
                            ("Host", None), ("Host", "other.example"),
                            ("Origin", "http://other.example"), ("Sec-Fetch-Site", "cross-site")):
            with self.subTest(field=name, omitted=value is None):
                self.request(DETAIL, headers={name: value}, status=403)
                self.request("/api/turns", TURN, headers={name: value}, status=403)
        self.request(DETAIL + "/stop", STOP, headers={"Origin": None}, status=403)
        for name, value in (("host", self.authority), ("origin", self.server.origin),
                            ("x-pam-chat", self.server.token), ("sec-fetch-site", "same-origin")):
            with self.subTest(duplicate=name):
                self.request("/api/turns", TURN, extra=[(name, value)], status=403)
        self.assertEqual(self.chat.method_calls, [])

    def test_reject_malformed_or_oversized_messages_before_dispatch(self):
        for body in (b"", b"[]", b"null", b"{", b'{"key":1,"key":2}', b'{"prompt":"\xff"}',
                     b'{"prompt":"' + b"x" * 32768 + b'"}'):
            with self.subTest(size=len(body)):
                self.request("/api/turns", body, status=400)
        for name, value in (("Content-Type", "text/plain"), ("Content-Length", None),
                            ("Content-Length", "-1"), ("Transfer-Encoding", "chunked")):
            with self.subTest(header=name, value=value):
                self.request("/api/turns", b"{}", headers={name: value}, status=400)
        for name, value in (("content-length", "2"), ("content-type", "application/json")):
            self.request("/api/turns", b"{}", extra=[(name, value)], status=400)
        self.assertEqual(self.chat.method_calls, [])

    def test_only_exact_paths_and_conversation_ids_are_routable(self):
        for path in (DETAIL[:-1], DETAIL + "0", "/api/conversations/" + CID.upper(),
                     DETAIL + "/other", "/api/state?model=x", "/api/unknown"):
            with self.subTest(path=path):
                self.request(path, status=404)
        self.request(DETAIL + "/stop", status=404)
        self.request(DETAIL + "/retry", TURN, status=404)
        self.request(DETAIL, TURN, status=404)
        self.assertEqual(self.chat.method_calls, [])

    def test_unexpected_exception_is_redacted(self):
        self.chat.submit.side_effect = RuntimeError("private provider diagnostic " + TURN["prompt"])
        result = self.request("/api/turns", TURN, status=503)
        self.assertNotIn("private provider diagnostic", result["error"])
        self.assertNotIn(TURN["prompt"], result["error"])
        self.chat.submit.assert_called_once_with(TURN)


class ChatIntegrationTests(LoopbackCase):
    def test_retry_and_stop_real_turn_while_answer_is_running(self):
        ready, release, exited = Event(), Event(), Event()
        attempts = []
        clock = self.enterContext(patch("pach_harness.chat_store.time", wraps=time))
        clock.monotonic.return_value = 100.0

        def run(*, emit, prompt, **kwargs):
            attempts.append(prompt)
            emit("start", "plan", dict(label="Coordinator", task="Plan", parents=[]))
            emit("delta", "plan", dict(text="Answer directly."))
            emit("done", "plan", dict(input_tokens=2, output_tokens=2))
            emit("start", "answer", dict(label="Assistant", task="Respond", parents=["plan"]))
            # Advance beyond the coalescing window so a live poll sees this chunk.
            clock.monotonic.return_value = 101.0
            emit("delta", "answer", dict(text="In progress"))
            ready.set()
            try:
                if release.wait(5):
                    emit("delta", "answer", dict(text="Late reply"))
                    emit("done", "answer", dict(input_tokens=4, output_tokens=2))
            finally:
                exited.set()

        directory = self.enterContext(TemporaryDirectory())
        config = dict(local_qwen=True, model="synthetic")
        chat = self.enterContext(closing(Chat(directory, config, provider="test", remote=False, runner=run)))
        self.addCleanup(release.set)
        self.start(chat)
        body = TURN | {"conversation_id": None, "mode": "auto"}
        first = self.request("/api/turns", body)
        self.assertTrue(ready.wait(3))
        path = "/api/conversations/" + first["id"]
        self.assertEqual(self.request("/api/turns", body)["id"], first["id"])
        self.request("/api/turns", body | {"prompt": "Different prompt"}, status=409)
        turn, = self.request(path)["turns"]
        user, plan, answer = turn["nodes"]
        self.assertEqual(plan["text"], "Answer directly.")
        self.assertEqual(plan["parents"], [user["id"]])
        self.assertEqual(answer["parents"], [plan["id"]])
        self.assertEqual(answer["status"], "running")
        self.assertEqual(answer["text"], "In progress")
        stopped = self.request(path + "/stop", dict(turn_id=turn["id"]))
        self.assertEqual(stopped["status"], "cancelled")
        release.set()
        self.assertTrue(exited.wait(3))
        saved, = self.request(path)["turns"]
        self.assertEqual(saved["nodes"][-1]["status"], "cancelled")
        self.assertEqual(saved["nodes"][-1]["text"], "In progress")
        self.assertEqual(attempts, [body["prompt"]])
