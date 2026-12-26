"""Offline checks across the chat worker, native publication fence and Console mirror."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import studio_server
from pach_harness.chat_console import Mirror, ingress
from pach_harness.chat_native import Sender
from pach_harness.chat_store import Chat, ChatError


KEY = "a" * 64


def message(prompt, cid=None):
    return dict(key=uuid4().hex, conversation_id=cid, prompt=prompt, mode="direct")


def reply(*, emit, prompt, **kwargs):
    emit("start", "answer", dict(label="Assistant", parents=[], task="Respond."))
    emit("delta", "answer", dict(text="Reply to " + prompt))
    emit("done", "answer", dict(input_tokens=2, output_tokens=3))


def publish(cid, tid, payload, progress):
    info = dict(project="pam-chat", repo="in-" + cid[:16], pipeline="run-" + cid[:16],
                path="/turn.json", commit=tid, job=tid)
    progress("Waiting for PPS.", info)
    return info


def finished(chat, cid):
    until = time.monotonic() + 4
    while time.monotonic() < until:
        turn = chat.detail(cid)["turns"][-1]
        if turn["status"] in ("completed", "failed", "cancelled"):
            return turn
        time.sleep(0.01)
    raise AssertionError("turn did not finish")


class ChatDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "chat"
        self.runner = Mock(side_effect=reply)
        self.pipeline = Mock()
        self.pipeline.publish.side_effect = publish

    def chat(self, mirror=None, model="first"):
        config = dict(model=model, endpoint="http://127.0.0.1:1234", local_qwen=True, key="")
        return closing(Chat(self.path, config, provider="model", remote=False,
                            runner=self.runner, pipeline=self.pipeline, mirror=mirror))

    def test_loopback_live_progress_stop_fence_and_answer_history(self):
        waiting, release = Event(), Event()
        with ingress(self.root / "mirror.db", KEY, port=0) as server:
            sender = Sender(server.server_port, KEY)
            sender.post()

            def send(data):
                sender.post(data)
                if json.loads(data)["turn"]["status"] == "publishing":
                    waiting.set()

            def hold(*args):
                info = publish(*args)
                release.wait(6)
                return info

            self.pipeline.publish.side_effect = hold
            request = message("one")
            with self.chat(Mock(post=send)) as chat:
                cid = chat.submit(request)["id"]
                try:
                    self.assertTrue(waiting.wait(4))
                    turn = server.mirror.read(cid)["turns"][0]
                    tid = turn["id"]
                    self.assertEqual(turn["status"], "publishing")
                    self.assertEqual(turn["nodes"][-1]["parents"], [tid + ":answer"])
                    with self.assertRaisesRegex(ChatError, "Publication has started"):
                        chat.stop(cid, {"turn_id": tid})
                    with self.assertRaises(ChatError):
                        chat.submit(message("overlap", cid))
                    self.assertEqual([t["id"] for t in chat.submit(request)["turns"]], [tid])
                finally:
                    release.set()
                first = finished(chat, cid)
                self.assertEqual(first["status"], "completed")
                self.assertEqual(first["nodes"][-1]["native"]["job"], tid)
                self.pipeline.publish.assert_called_once()
                packet = json.loads(self.pipeline.publish.call_args.args[2])
                self.assertEqual(packet["nodes"], first["nodes"][:-1])
                chat.submit(message("two", cid))
                second = finished(chat, cid)
                self.assertEqual(second["status"], "completed")
                self.assertEqual(second["nodes"][0]["parents"], [tid + ":answer"])
                self.assertEqual(self.runner.call_args.kwargs["history"], [
                    dict(role="user", content="one"), dict(role="assistant", content="Reply to one")])
            self.assertEqual(server.mirror.read(cid)["turns"], [first, second])

    def test_stop_before_publication_and_unknown_outcome_are_never_replayed(self):
        ready, release = Event(), Event()

        def hold(**kwargs):
            reply(**kwargs)
            ready.set()
            release.wait(5)

        self.runner.side_effect = hold
        self.pipeline.publish.side_effect = OSError("private failure")
        first, second = message("stop"), message("ambiguous")
        with self.chat() as chat:
            queued = chat.submit(first)
            try:
                self.assertTrue(ready.wait(4))
                stopped = chat.stop(queued["id"], {"turn_id": queued["turns"][0]["id"]})
                self.assertEqual(stopped["status"], "cancelled")
            finally:
                release.set()
            failed = finished(chat, chat.submit(second)["id"])
            self.assertEqual(failed["status"], "failed")
            self.assertIn("unconfirmed", failed["error"])
            self.assertNotIn("private", failed["error"])
        with self.chat() as chat:
            self.assertEqual(chat.submit(first)["status"], "cancelled")
            self.assertEqual(chat.submit(second)["turns"], [failed])
        self.pipeline.publish.assert_called_once()
        self.assertEqual(self.pipeline.publish.call_args.args[1], failed["id"])

    def test_interrupted_publish_preserves_original_model_and_never_reissues_write(self):
        started, release = Event(), Event()

        def hold(*args):
            info = publish(*args)
            started.set()
            release.wait(5)
            return info

        self.pipeline.publish.side_effect = hold
        request = message("interrupt")
        recovery = self.root / "recovery"
        recovery.mkdir(mode=0o700)
        filename = "native-conversations.sqlite3"
        with self.chat(Mock()) as chat:
            cid = chat.submit(request)["id"]
            try:
                self.assertTrue(started.wait(4))
                # Snapshot the committed publication intent before PPS returns or the worker closes.
                with closing(sqlite3.connect(self.path / filename)) as src, \
                        closing(sqlite3.connect(recovery / filename)) as dst:
                    src.backup(dst)
                (recovery / filename).chmod(0o600)
            finally:
                release.set()
        self.path = recovery
        mirror = Mock()
        with self.chat(mirror, model="second") as chat:
            self.assertEqual(chat.state()["conversations"], [])
            with self.assertRaises(ChatError):
                chat.detail(cid)
        mirror.post.assert_called_once()
        data = json.loads(mirror.post.call_args.args[0])
        self.assertEqual(data["model"], "first")
        self.assertEqual(data["turn"]["status"], "failed")
        self.assertIn("interrupted", data["turn"]["error"])
        with self.chat(mirror) as chat:
            self.assertEqual(chat.submit(request)["turns"], [data["turn"]])
        self.pipeline.publish.assert_called_once()
        self.runner.assert_called_once()

    def test_outbox_survives_disconnect_and_console_rejects_untrusted_or_stale_updates(self):
        def execute(*, emit, **kwargs):
            emit("start", "sandbox", dict(label="Python sandbox", parents=[], task="Run supplied code."))
            emit("delta", "sandbox", dict(text="Exit code 0. Result 42."))
            emit("done", "sandbox", dict(input_tokens=None, output_tokens=None, exit_code=0))
            emit("start", "answer", dict(label="Assistant", parents=["sandbox"], task="Explain result."))
            emit("delta", "answer", dict(text="The result is 42."))
            emit("done", "answer", dict(input_tokens=10, output_tokens=6))

        self.runner.side_effect = execute
        offline = Mock()
        offline.post.side_effect = OSError("unavailable")
        with self.chat(offline) as chat:
            cid = chat.submit(message("persist") | dict(mode="code"))["id"]
            turn = finished(chat, cid)
            self.assertEqual(turn["status"], "completed")
            packet = json.loads(self.pipeline.publish.call_args.args[2])
            sandbox = packet["nodes"][1]
            self.assertEqual(sandbox["exit_code"], 0)
            self.assertEqual(packet["nodes"][2]["parents"], [sandbox["id"]])
        self.assertTrue(offline.post.called)
        path = self.root / "mirror.db"
        with ingress(path, KEY, port=0) as server:
            sender = Sender(server.server_port, KEY)
            raw = offline.post.call_args.args[0]
            with self.assertRaises(ChatError):
                Sender(server.server_port, "b" * 64).post(raw)
            with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
                conn.request("POST", "/snapshot", raw, {"Origin": studio_server.ORIGIN, "X-Pam-Ingress": KEY})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 403)
            data = dict(id=cid, title="persist", turn=turn, sequence=1, model="first")
            for change in (dict(parents=["missing"]), dict(native={"project": "other"})):
                bad = turn | dict(nodes=turn["nodes"][:-1] + [turn["nodes"][-1] | change])
                with self.assertRaises(ChatError):
                    sender.post(json.dumps(data | dict(turn=bad)).encode())
            self.assertEqual(server.mirror.read()["conversations"], [])
            publishing = turn | dict(status="publishing", finished_at=None,
                                     nodes=turn["nodes"][:-1] + [turn["nodes"][-1] | dict(
                                         status="running", finished_at=None)])
            sender.post(json.dumps(data | dict(sequence=2, turn=publishing)).encode())
            sender.post(json.dumps(data).encode())
            self.assertEqual(server.mirror.read(cid)["status"], "publishing")
            with self.chat(sender) as chat:
                self.assertEqual(chat.detail(cid)["turns"], [turn])
            self.assertEqual(server.mirror.read(cid)["turns"], [turn])
            sender.post(json.dumps(data | dict(sequence=2**63 - 1, turn=publishing)).encode())
        with closing(Mirror(path)) as reopened:
            self.assertEqual(reopened.read(cid)["turns"], [turn])
        self.pipeline.publish.assert_called_once()
        self.runner.assert_called_once()

    def test_console_only_exposes_read_routes_with_separate_pam_chat_grant(self):
        mirror = Mock()
        mirror.read.return_value = {"conversations": []}
        server = self.enterContext(studio_server.StudioHTTP(0, None, mirror))
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        token = "f" * 32
        route = "/agent-studio/v1/conversations"

        def request(method, path):
            with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
                conn.request(method, path, headers={"authn-token": token})
                with conn.getresponse() as response:
                    self.assertIn("no-store", response.getheader("Cache-Control"))
                    response.read()
                    return response.status

        with patch.object(studio_server.http.client, "HTTPConnection") as rpc:
            response = rpc.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            grant = dict(authorized=True, principal=studio_server.OWNER, missing=[], satisfied=["PROJECT_LIST_REPO"])
            response.read.return_value = json.dumps(grant).encode()
            self.assertEqual(request("GET", route), 403)
            body = json.loads(rpc.return_value.request.call_args.args[2])
            self.assertEqual(body["resource"], dict(type="PROJECT", name="pam-chat"))
            self.assertCountEqual(body["permissions"], ["PROJECT_LIST_REPO", "REPO_READ"])
            grant["satisfied"].append("REPO_READ")
            response.read.return_value = json.dumps(grant).encode()
            self.assertEqual(request("POST", route), 404)
            mirror.read.assert_not_called()
            self.assertEqual(request("GET", route), 200)
            mirror.read.assert_called_once_with(None)
            cid = uuid4().hex
            self.assertEqual(request("GET", route + "/" + cid), 200)
            mirror.read.assert_called_with(cid)
