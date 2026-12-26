"""Loopback Console requests against a private store, without model or cluster access."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import ANY, Mock, patch
from uuid import uuid4

from pach_harness import studio_server as server
from pach_harness.studio_native import StudioNative
from pach_harness.studio_store import StudioStore


OWNER = "user:reviewer@pam.local"
AGENT = dict(name="Review", description="", instructions="Summarize", objective="Check the brief",
             model="demo", tools=["read", "delegate", "publish"], repo="agent-inputs", path="/brief.txt",
             max_tokens=512, timeout_s=60, sandbox="isolated", approval=True, interval_min=0)


class StudioServerTests(unittest.TestCase):
    def setUp(self):
        self.auth = self.enterContext(patch.object(server, "authorize", return_value=OWNER))
        self.enterContext(patch.object(server, "local_ready", return_value=False))
        self.enterContext(patch.object(server.studio_model, "_POLL", 0))
        self.native = Mock(spec=StudioNative)
        self.native.permitted.return_value = True
        self.native.repo_permitted.return_value = True
        self.native.read.return_value = "A synthetic brief."
        directory = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(StudioStore(Path(directory) / "studio.db")))
        self.studio = server.Studio(self.store, self.native, {})
        self.http = self.enterContext(server.StudioHTTP(0, self.studio))
        thread = Thread(target=self.http.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    def request(self, route, body=None, *, status=200, origin="http://localhost:4000"):
        headers = {"authn-token": "a" * 32, "Content-Type": "application/json", "Origin": origin}
        with closing(HTTPConnection(*self.http.server_address, timeout=3)) as conn:
            conn.request("GET" if body is None else "POST", "/agent-studio/v1" + route, body, headers)
            with conn.getresponse() as response:
                result = json.load(response)
                self.assertEqual(response.status, status, result)
                self.assertIn("no-store", response.getheader("Cache-Control"))
                if status != 200:
                    self.assertEqual(set(result), {"error"})
                return result

    def post(self, route, **params):
        return self.request(route, json.dumps(dict(key=uuid4().hex, **params)))

    def queue(self, **overrides):
        agent = self.post("/agents", definition=AGENT | overrides)
        run = self.post(f"/agents/{agent['id']}/run", revision=agent["revision"])
        self.assertEqual(run["status"], "queued")
        return "/runs/" + run["id"]

    def test_malformed_or_unauthorized_requests_cannot_create_or_read(self):
        for body in (b"{", b"[]", b'{"key":1,"key":2}', b'{"key":"\xff"}'):
            with self.subTest(body=body):
                self.request("/agents", body, status=400)
        valid = json.dumps(dict(key=uuid4().hex, definition=AGENT))
        self.request("/agents", valid, status=403, origin="https://other.example")
        self.auth.assert_not_called()
        for principal in (None, "user:peer@example.test"):
            self.auth.return_value = principal
            self.request("/agents", valid, status=403)
            self.request("/state", status=403)
        self.auth.return_value = OWNER
        self.assertEqual(self.request("/state")["agents"], [])
        self.native.publish.assert_not_called()

    def test_demo_approval_publishes_only_the_reviewed_result(self):
        route = self.queue()
        self.studio.execute(self.store.take())
        draft = self.request(route)
        self.assertEqual(draft["status"], "waiting_approval")
        self.assertIn("Reference has 3 words", draft["output"])
        self.assertGreater(draft["output_tokens"], 0)
        self.assertEqual([e["actor"] for e in draft["events"] if e["kind"] == "result"],
                         ["specialist", "root"])
        self.native.publish.assert_not_called()
        self.assertIsNone(self.store.take())
        self.post(route + "/approve")
        self.studio.execute(self.store.take())
        self.native.read.assert_called_once_with("agent-inputs", "/brief.txt", ANY)
        self.native.publish.assert_called_once_with(draft["id"], draft["output"], ANY)
        completed = self.request("/state")["runs"][0]
        self.assertEqual((completed["id"], completed["status"]), (draft["id"], "completed"))
        self.assertEqual(completed["output_tokens"], draft["output_tokens"])

    def test_role_revoked_during_generation_blocks_publication(self):
        route = self.queue(approval=False)
        self.native.permitted.side_effect = [True, True, True, False]
        self.studio.execute(self.store.take())
        run = self.request(route)
        self.assertTrue(run["output"])
        self.assertEqual(run["status"], "failed")
        self.assertIn("access", run["error"])
        self.native.publish.assert_not_called()

    def test_repo_revocation_prevents_read_and_model_dispatch(self):
        for after_read in (False, True):
            route = self.queue(tools=["read"], approval=False)
            self.native.repo_permitted.side_effect = [True, False] if after_read else [False]
            with patch.object(server.studio_model, "_demo") as provider:
                self.studio.execute(self.store.take())
                provider.assert_not_called()
            self.assertEqual(self.native.read.call_count, int(after_read))
            self.assertEqual(self.request(route)["status"], "failed")

    def test_pause_and_changed_grant_just_before_publication(self):
        route = self.queue(approval=False)
        finish = self.store.finish
        transitions = []

        def interrupt(run_id, status, error=""):
            if status == "publishing":
                # Console access still works but the worker's exact project grant has changed.
                transitions.append(self.post(route + "/pause")["status"])
                self.native.permitted.return_value = False
                transitions.append(self.post(route + "/resume")["status"])
            return finish(run_id, status, error)

        with patch.object(self.store, "finish", interrupt):
            self.studio.execute(self.store.take())
        self.assertEqual(transitions, ["paused", "running"])
        self.native.publish.assert_not_called()
        run = self.request(route)
        self.assertEqual(run["status"], "failed")
        self.assertIn("access", run["error"])

    def test_poll_and_cancel_during_output(self):
        route = self.queue(approval=False)
        observations = []

        def generate(definition, context, emit, check, *, config):
            emit("root", "output", "Partial")
            observations.append(self.request(route))
            self.post(route + "/cancel")
            check()
            observations.append("continued after cancellation")

        with patch.object(server.studio_model, "generate", generate):
            self.studio.execute(self.store.take())
        live, = observations
        self.assertEqual((live["status"], live["output"]), ("running", "Partial"))
        cancelled = self.request(route)
        self.assertEqual((cancelled["status"], cancelled["output"]), ("cancelled", "Partial"))
        self.native.publish.assert_not_called()
