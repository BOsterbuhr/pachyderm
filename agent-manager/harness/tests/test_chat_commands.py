"""Exercise both loopback HTTP boundaries without models, pods or credentials."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import chat_commands as commands, studio_server as studio
from pach_harness.chat_console import ingress
from pach_harness.chat_native import Sender
from pach_harness.chat_store import ChatError


MODEL = "llama-3.1-8b-instruct"
TOKEN, KEY = "c" * 32, "b" * 64
BASE = studio.PREFIX + "/conversations"
NEW = dict(prompt="Test 日本語", key="a" * 32, mode="team", conversation_id=None)


def wait_until(fn):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(.01)
    raise AssertionError("Timed out waiting for command channel.")


class ConsoleCommands(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(commands, "_POLL", .01))
        temp = self.enterContext(TemporaryDirectory())
        self.private = self.enterContext(ingress(Path(temp) / "db", KEY, 0))
        self.sender = Sender(self.private.server_port, KEY)
        self.relay = self.private.mirror.commands
        self.auth = self.enterContext(patch.object(studio, "authorize", return_value=studio.OWNER))
        self.http = self.enterContext(studio.StudioHTTP(0, None, self.private.mirror))
        worker = threading.Thread(target=self.http.serve_forever, args=(.01,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.http.shutdown)
        self.chat = Mock(remote=False, pipeline=True, mirror=self.sender, closing=False,
                         config=dict(model=MODEL, local_llama=True))
        self.chat.state.return_value = dict(model=MODEL, conversations=[])
        self.poll = dict(session=uuid4().hex, reply=None, conversations=[], model=MODEL)

    def request(self, path="", body=None, *, code=200, **extra):
        headers = {"authn-token": TOKEN, "Content-Type": "application/json", "Origin": studio.ORIGIN, **extra}
        with closing(HTTPConnection(*self.http.server_address, timeout=6)) as conn:
            conn.request("GET" if body is None else "POST", BASE + path,
                         None if body is None else json.dumps(body), headers)
            with conn.getresponse() as response:
                data = json.load(response)
                self.assertEqual(response.status, code, data)
                self.assertIn("no-store", response.getheader("Cache-Control"))
                return data

    def test_submit_and_stop_wait_for_host_acceptance_without_waiting_for_snapshot(self):
        cid, tid = uuid4().hex, uuid4().hex
        result = dict(id=cid, turn_id=tid)

        def accept(body):
            self.chat.state.return_value["conversations"] = [dict(id=cid, title="private")]
            return result

        self.chat.accept.side_effect = accept
        self.chat.detail.return_value = dict(turns=[dict(id=tid, status="running")])
        with commands.connect(self.sender, self.chat):
            wait_until(lambda: self.relay.status()["online"])
            self.assertEqual(self.request("/turns", NEW), result)
            self.chat.accept.assert_called_once_with(NEW)
            self.auth.assert_called_once_with(TOKEN, conversations=True)
            self.assertEqual(self.request(), dict(conversations=[], harness=dict(
                online=True, model=MODEL, conversations=[cid])))
            stop = dict(turn_id=tid, conversation_id=cid)
            self.assertEqual(self.request("/stop", stop), result)
            self.auth.assert_called_with(TOKEN, conversations=True)
            self.chat.stop.assert_called_once_with(cid, {"turn_id": tid})
            self.request("/stop", dict(stop, turn_id=uuid4().hex), code=409)
            self.chat.stop.assert_called_once()
            followup = dict(NEW, key=uuid4().hex, conversation_id=cid, mode="code")
            self.assertEqual(self.request("/turns", followup), result)
            self.chat.accept.assert_called_with(followup)
        self.assertEqual(self.request()["harness"], dict(online=False, model="", conversations=[]))
        self.request("/turns", NEW, code=409)

    def test_only_reviewers_with_chat_grants_and_same_origin_can_mutate(self):
        stop = dict(conversation_id=uuid4().hex, turn_id=uuid4().hex)
        for path, body in (("/turns", NEW), ("/stop", stop)):
            self.request(path, code=404)
            self.request(path, body, code=403, Origin="https://other.invalid")
            self.request(path, body, code=403, **{"Sec-Fetch-Site": "cross-site"})
            self.request(path, body, code=403, **{"authn-token": ""})
            for principal in (None, "user:peer@pam.local"):
                self.auth.return_value = principal
                self.request(path, body, code=403)
                self.auth.assert_called_with(TOKEN, conversations=True)
        self.assertIsNone(self.relay.pending)

    def test_no_custom_model_arbitrary_fields_or_stale_conversation(self):
        for body in [dict(NEW, endpoint="http://localhost"), dict(NEW, model="custom"),
                     dict(NEW, prompt=" "), dict(NEW, prompt="a" * 4001), dict(NEW, prompt="\x00"),
                     dict(NEW, mode="shell"), dict(NEW, key="bad"), dict(NEW, conversation_id=False)]:
            self.request("/turns", body, code=400)
        self.request("/stop", dict(NEW, turn_id=uuid4().hex), code=400)
        self.sender.poll(self.poll)
        self.request("/turns", dict(NEW, conversation_id=uuid4().hex), code=409)
        for override in (dict(remote=True), dict(pipeline=None), dict(config={"model": MODEL}),
                         dict(config={"model": "unmanaged", "local_llama": True})):
            with patch.multiple(self.chat, **override), self.assertRaises(ChatError):
                with commands.connect(self.sender, self.chat):
                    self.fail("Untrusted profile accepted")
        self.chat.accept.assert_not_called()

    def test_private_ingress_authentication_lease_and_exclusive_session(self):
        with self.assertRaises(ChatError):
            Sender(self.private.server_port, "e" * 64).poll(self.poll)
        with closing(HTTPConnection(*self.private.server_address, timeout=3)) as conn:
            conn.request("POST", "/poll", json.dumps(self.poll), {"Origin": studio.ORIGIN, "X-Pam-Ingress": KEY})
            with conn.getresponse() as response:
                self.assertEqual(response.status, 403)
        self.assertFalse(self.request()["harness"]["online"])
        with patch.object(commands, "_LEASE", .2):
            self.sender.poll(self.poll)
            with self.assertRaises(ChatError):
                self.sender.poll(dict(self.poll, session=uuid4().hex))
            self.assertTrue(self.request()["harness"]["online"])
            wait_until(lambda: not self.relay.status()["online"])
            self.request("/turns", NEW, code=409)

    def test_one_claim_for_concurrent_retry_and_no_redelivery_after_lost_poll(self):
        self.sender.poll(self.poll)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.request, "/turns", NEW)
            wait_until(lambda: self.relay.pending is not None)
            command = self.sender.poll(self.poll)["command"]
            self.assertEqual(command["body"], NEW)
            self.assertFalse(first.done())
            self.request("/turns", dict(NEW, key=uuid4().hex), code=409)
            event = self.relay.pending.done
            with patch.object(event, "wait", wraps=event.wait) as waiting:
                retry = pool.submit(self.request, "/turns", NEW)
                wait_until(lambda: waiting.called)
            self.assertIsNone(self.sender.poll(self.poll)["command"])
            self.assertFalse(first.done())
            wrong = dict(ticket=uuid4().hex, error="unknown")
            self.sender.poll(dict(self.poll, reply=wrong))
            self.assertFalse(first.done())
            result = dict(id=uuid4().hex, turn_id=uuid4().hex)
            ack = dict(ticket=command["ticket"], result=result)
            self.sender.poll(dict(self.poll, reply=ack, conversations=[result["id"]]))
            self.assertEqual(first.result(timeout=1), result)
            self.assertEqual(retry.result(timeout=1), result)

    def test_uncertain_delivery_expires_and_provider_errors_stay_private(self):
        self.sender.poll(self.poll)
        with patch.object(commands, "_WAIT", .15), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.request, "/turns", NEW, code=503)
            wait_until(lambda: self.relay.pending is not None)
            self.assertIsNotNone(self.sender.poll(self.poll)["command"])
            self.assertIn("did not confirm", first.result(timeout=2)["error"])
            self.assertIsNone(self.sender.poll(self.poll)["command"])
        self.sender.poll(dict(session=self.poll["session"], disconnect=True))
        self.chat.accept.side_effect = OSError("private diagnostics")
        with commands.connect(self.sender, self.chat):
            wait_until(lambda: self.relay.status()["online"])
            self.assertNotIn("private", self.request("/turns", NEW, code=503)["error"])
        self.chat.accept.assert_called_once()

    def test_untrusted_private_payload_cannot_select_a_tool_or_endpoint(self):
        for action, body in (("exec", NEW), ("turns", dict(NEW, endpoint="other"))):
            reply = commands._execute(self.chat, dict(ticket=uuid4().hex, action=action, body=body))
            self.assertIn("error", reply)
        self.chat.accept.assert_not_called()
        self.chat.stop.assert_not_called()

    def test_reconnect_after_upgrade_and_retry_only_the_acknowledgement(self):
        poll = self.sender.poll
        faults = ["startup", "ack"]

        def interrupted(request):
            if faults and (faults[0] == "startup" or request.get("reply")):
                faults.pop(0)
                raise OSError
            return poll(request)

        self.chat.accept.return_value = dict(id=uuid4().hex, turn_id=uuid4().hex)
        with patch.object(self.sender, "poll", interrupted), commands.connect(self.sender, self.chat):
            wait_until(lambda: self.relay.status()["online"])
            self.assertEqual(self.request("/turns", NEW), self.chat.accept.return_value)
        self.chat.accept.assert_called_once_with(NEW)
        self.assertFalse(faults)
