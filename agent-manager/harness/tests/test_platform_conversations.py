"""Model chat through the real Manager, PPS adapter and MCP host, with no network."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from queue import Empty, Queue
from threading import Event
import time
import unittest
from unittest.mock import patch

from pach_harness import platform_client, platform_model as model
from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.platform_provider import Provider, ProviderError
from pach_harness.platform_service import Manager
from test_platform_chat_pps import ConversationCLI
from test_platform_service import FakeJournal


SECRET = "synthetic-credential-value"
CONNECTION = dict(name="Test", endpoint="https://model.example.org/v1/chat/completions",
                  model="synthetic-model", api_key=SECRET, max_agents=3)
FIRST = dict(message="Review a synthetic design", request_id="request-1")
AGENTS = [dict(name="writer", needs=[], task="Write a draft"),
          dict(name="editor", needs=["writer"], task="Review the draft")]


class BoundedEvent(Event):
    def wait(self, timeout=None):
        return super().wait(4)


class Broker(ConversationCLI):
    """Starting PPS work queues a new commit. The test drives the datums independently."""

    def __init__(self):
        super().__init__()
        self.pending = Queue()
        self.reject = False
        self.stale = []

    def complete(self, commit):
        self.pending.put(commit)

    def dispatch(self, verb, resource, *args, data):
        if (verb, resource) == ("wait", "job"):
            # Verification starts as soon as the response is available to a worker.
            deadline = time.monotonic() + 3
            while args[0] not in self.commits:
                if time.monotonic() > deadline:
                    raise PipelineError("No job receipt")
                time.sleep(.001)
            if self.reject:
                raise PipelineError("Synthetic verification failure")
        return super().dispatch(verb, resource, *args, data=data)

    def poll(self, receipt):
        self.requests.append(receipt)
        wrong = dict(receipt, commit="f" * 32)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            # A stale job must never receive the result or claim another turn.
            stale = self.manager.chats.datum(wrong)
            if stale is not None:
                self.stale.append(stale)
            try:
                result = self.manager.chats.datum(receipt)
            except model.Rejected:
                self.failed_poll = True
                return None  # The real HTTP adapter receives a 409 and exits without output.
            if result is not None:
                return None if result == {"skip": True} else result
            time.sleep(.001)
        raise AssertionError("Worker timed out")

    def drive(self, future):
        deadline = time.monotonic() + 8
        while not future.done():
            if time.monotonic() > deadline:
                raise AssertionError("Manager timed out")
            try:
                commit = self.pending.get(timeout=.01)
            except Empty:
                continue
            super().complete(commit)
        future.result()


class ConversationHarness(unittest.TestCase):
    def setUp(self):
        self.db = FakeJournal()
        self.pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.cli = Broker()
        self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.enterContext(patch("pach_harness.platform_conversations.Event", BoundedEvent))
        self.complete = self.enterContext(patch.object(Provider, "_complete", side_effect=self.infer))
        self.queued = []
        self.restart()
        self.audit = []
        self.host = platform_client.Host(self.transport)

    def restart(self):
        self.manager = Manager(self.db, self.pps)
        self.cli.manager = self.manager
        self.addCleanup(self.manager.pool.shutdown)
        self.manager.pool.submit = lambda *args: self.queued.append(args)

    def transport(self, path, body):
        if path == "/audit":
            self.audit.append(body)
            return self.manager.audit(body)
        self.assertEqual(path, "/api")
        try:
            return self.manager.api(model.CLIENT, **body)
        except model.Rejected as exc:
            return dict(error=str(exc))

    def infer(self, messages, tokens, **kwargs):
        if len(messages) == 1:
            return "OK"
        system = messages[0]["content"]
        if system.startswith("Plan "):
            return json.dumps(dict(agents=AGENTS))
        data = json.loads(messages[-1]["content"])
        if data["task"] == AGENTS[0]["task"]:
            self.assertEqual(data["inputs"], {})
            return "Synthetic draft"
        if data["task"] == AGENTS[1]["task"]:
            self.assertEqual(data["inputs"], {"writer": "Synthetic draft"})
            return "Approved"
        self.assertEqual(data["inputs"], {"editor": "Approved"})
        return "Final answer"

    def api(self, action, **args):
        if action == "send":
            args.setdefault("revision", self.manager.state.get("_chat_connection", {}).get("revision"))
        return self.manager.api(model.HUMAN, "chat_" + action, args)

    def drive(self):
        fn, *args = self.queued.pop(0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.cli.drive(pool.submit(fn, *args))
        self.assertFalse(self.manager.chats.slots)


class ConversationsTests(ConversationHarness):
    def test_two_turns_one_graph_with_verified_outputs_and_history(self):
        connected = self.api("connect", **CONNECTION)
        self.assertTrue(connected["connection"]["authenticated"])
        first = self.api("send", **FIRST)
        self.assertEqual(first, self.api("send", **FIRST))
        cid = first["conversation"]
        with self.assertRaises(model.Rejected):
            self.api("send", **dict(FIRST, message="different"))
        with self.assertRaises(model.Rejected):
            self.api("send", conversation=cid, request_id="other", message="Too early")
        self.assertEqual(len(self.queued), 1)
        self.drive()
        self.assertEqual(first, self.api("send", **FIRST))
        self.assertFalse(self.queued)
        second = self.api("send", conversation=cid, request_id="request-2", message="Follow up")
        self.assertNotEqual(first["id"], second["id"])
        self.drive()
        state = self.api("state", conversation=cid)
        one, two = state["conversation"]["turns"]
        self.assertEqual([one["status"], two["status"]], ["completed", "completed"])
        self.assertEqual(two["answer"], "Final answer")
        self.assertEqual([n["name"] for n in one["nodes"]], ["planner", "writer", "editor", "assistant"])
        self.assertEqual([n["needs"] for n in one["nodes"]], [[], ["planner"], ["writer"], ["editor"]])
        for a, b in zip(one["nodes"], two["nodes"]):
            self.assertEqual(a["pipeline"], b["pipeline"])
            self.assertNotEqual(a["commit"], b["commit"])
            for node in (a, b):
                self.assertEqual(node["status"], "completed")
                path = f'{node["pipeline"]}@{node["commit"]}:/output.txt'
                self.assertEqual(self.cli.files[path], node["text"].encode())
        self.assertEqual(self.cli.writes.count(("create", "pipeline")), 4)
        self.assertEqual(len(self.cli.requests), 8)
        self.assertTrue(self.cli.stale)
        self.assertTrue(all(s == {"skip": True} for s in self.cli.stale))
        self.assertEqual(self.complete.call_count, 9)
        history = self.complete.call_args_list[5].args[0][1:-1]
        self.assertEqual(history, [dict(role="user", content=FIRST["message"]),
                                   dict(role="assistant", content=one["answer"])])
        for obj in (self.db.data, connected, state, self.cli.files, self.cli.pipelines, self.cli.requests):
            self.assertNotIn(SECRET, repr(obj))
        self.assertNotIn("_chats", self.manager.api(model.CLIENT, "state", {}))

    def test_only_reviewer_can_connect_and_failed_probe_keeps_original(self):
        for actor in (model.CLIENT, "unknown"):
            for action, args in (("chat_connect", CONNECTION), ("chat_state", {})):
                with self.assertRaises(model.Rejected):
                    self.manager.api(actor, action, args)
        with self.assertRaises(model.Rejected):
            self.manager.api("unknown", "chat_send", FIRST)
        with self.assertRaises(model.Rejected):
            self.api("send", **FIRST)
        with self.assertRaises(model.Rejected):
            self.api("connect", **dict(CONNECTION, name=SECRET))
        self.complete.assert_not_called()
        original = self.api("connect", **CONNECTION)
        self.complete.side_effect = ProviderError("Model request timed out.")
        with self.assertRaises(model.Rejected):
            self.api("connect", **dict(CONNECTION, model="other"))
        self.assertEqual(self.api("state")["connection"], original["connection"])
        self.assertNotIn(SECRET, self.db.data)

    def test_crash_interrupts_pending_turn_and_forgets_credential(self):
        self.api("connect", **CONNECTION)
        first = self.api("send", **FIRST)
        self.queued.clear()
        self.restart()
        state = self.api("state", conversation=first["conversation"])
        self.assertFalse(state["connection"]["ready"])
        turn, = state["conversation"]["turns"]
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["nodes"][0]["status"], "interrupted")
        self.assertEqual(self.api("send", **FIRST), first)
        with self.assertRaises(model.Rejected):
            self.api("send", request_id="later", message="Synthetic")
        self.assertFalse(self.queued)
        self.assertFalse(self.cli.writes)
        self.assertNotIn(SECRET, self.db.data)

    def test_failed_planner_verification_closes_slots_without_dispatch(self):
        self.api("connect", **CONNECTION)
        first = self.api("send", **FIRST)
        self.cli.reject = True
        self.drive()
        turn = self.api("inspect", conversation=first["conversation"], id=first["id"])
        self.assertEqual(turn["status"], "failed")
        self.assertTrue(turn["failure"])
        self.assertEqual(len(self.cli.history), 1)
        self.assertEqual(self.complete.call_count, 2)
        with self.assertRaises(model.Rejected):
            self.manager.chats.datum(self.cli.requests[0])
        self.assertEqual(first, self.api("send", **FIRST))
        self.assertFalse(self.queued)

    def test_abort_wakes_waiting_siblings_before_next_provider_call(self):
        self.api("connect", **dict(CONNECTION, max_agents=5))
        agents = [dict(name="role" + str(n), task="Inspect", needs=[]) for n in range(5)]
        self.complete.side_effect = [json.dumps({"agents": agents}), ProviderError("Stop.")]
        first = self.api("send", **FIRST)
        self.drive()
        turn = self.api("inspect", conversation=first["conversation"], id=first["id"])
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["failure"], "Stop.")
        self.assertEqual(self.complete.call_count, 3)  # Connection probe, plan, first assigned role.

    def test_model_service_failure_does_not_dispatch_or_publish_an_answer(self):
        self.api("connect", **CONNECTION)
        self.complete.side_effect = ProviderError("Model service rejected credentials.")
        first = self.api("send", **FIRST)
        self.drive()
        state = self.api("state", conversation=first["conversation"])
        turn, = state["conversation"]["turns"]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["answer"], "")
        self.assertEqual(turn["error"], "Model service rejected credentials.")
        self.assertEqual(len(self.cli.requests), 1)
        self.assertTrue(self.cli.failed_poll)
        self.assertFalse(any(path.endswith("/output.txt") for path in self.cli.files))
        self.assertNotIn(SECRET, self.db.data)

    def test_only_the_pinned_model_can_use_the_mounted_secret(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text(SECRET)
            with patch.dict("os.environ", PAM_CHAT_PRIVATE_ENDPOINT=CONNECTION["endpoint"],
                            PAM_CHAT_SECRET_MODEL=CONNECTION["model"], PAM_CHAT_API_KEY_FILE=str(path)):
                settings = dict(CONNECTION, api_key="", mounted=True)
                for key, value in (("model", "wrong"), ("endpoint", "https://other.example/v1/chat/completions")):
                    with self.assertRaises(model.Rejected):
                        self.api("connect", **dict(settings, **{key: value}))
                self.complete.assert_not_called()
                self.api("connect", **settings)
                self.assertNotIn(SECRET, repr(self.db.data))
                self.restart()
                self.assertTrue(self.api("state")["connection"]["ready"])
                path.unlink()
                self.restart()
                self.assertFalse(self.api("state")["connection"]["ready"])

    def test_stale_settings_and_disconnect(self):
        old = self.api("connect", **CONNECTION)["connection"]
        saved = self.api("connect", **CONNECTION)["connection"]
        with self.assertRaises(model.Rejected):
            self.api("send", revision=old["revision"], **FIRST)
        with self.assertRaises(model.Rejected):
            self.api("disconnect", revision=old["revision"])
        self.api("disconnect", revision=saved["revision"])
        self.assertIsNone(self.api("state")["connection"])
        self.assertIsNone(self.manager.chats.provider)
        self.assertFalse(self.queued)

    def test_rebinding_requires_a_new_conversation(self):
        self.api("connect", **CONNECTION)
        first = self.api("send", **FIRST)
        self.drive()
        self.api("connect", **dict(CONNECTION, model="replaced-model"))
        with self.assertRaises(model.Rejected):
            self.api("send", request_id="another-turn", message="test", conversation=first["conversation"])
        self.assertFalse(self.queued)

    def test_mcp_can_send_and_inspect_without_changing_credentials(self):
        names = {row["name"] for row in self.host.list_tools()}
        self.assertEqual({s for s in names if s.startswith("pachyderm_chat_")},
                         {"pachyderm_chat_send", "pachyderm_chat_inspect",
                          "pachyderm_chat_cancel", "pachyderm_chat_retry"})
        self.assertIn("error", self.host.call_tool("pachyderm_chat_connect", CONNECTION))
        self.api("connect", **CONNECTION)
        first = self.host.call_tool("pachyderm_chat_send", FIRST)
        self.assertNotIn("error", first)
        self.assertEqual(first, self.host.call_tool("pachyderm_chat_send", FIRST))
        self.assertEqual(len(self.queued), 1)
        self.drive()
        args = dict(conversation=first["conversation"], id=first["id"])
        receipt = self.host.call_tool("pachyderm_chat_inspect", args)
        self.assertEqual(receipt["answer"], "Final answer")
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["console"], first["console"])
        self.assertTrue(all(node["commit"] and "text" not in node for node in receipt["nodes"]))
        self.assertIn("error", self.host.call_tool("pachyderm_chat_send", dict(FIRST, api_key=SECRET)))
        for value in (self.audit, receipt):
            self.assertNotIn(SECRET, repr(value))
            self.assertNotIn(FIRST["message"], repr(value))
