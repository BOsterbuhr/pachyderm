"""Controller-level checks for transient streaming, billing, logs and checkpoints."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest.mock import patch

from pach_harness import platform_chat_history as ledger
from pach_harness import platform_chat_sandbox as sandbox, platform_model as model
from pach_harness.platform_provider import Provider, ProviderError
from test_platform_conversations import ConversationHarness, CONNECTION, FIRST, SECRET


class LiveProgress(ConversationHarness):
    def connect(self, **options):
        settings = dict(CONNECTION, stream=True, input_price=2, output_price=7)
        reply = self.api("connect", **dict(settings, **options))
        return reply["connection"]

    def measure(self, callback):
        original = Provider.for_role

        def observe(provider, role, settings, cancel):
            client = original(provider, role, settings, cancel)
            client._complete = lambda *_a, **_kw: callback(role, client)
            return client

        self.enterContext(patch.object(Provider, "for_role", observe))

    def test_failed_attempts_do_not_evict_the_last_completed_exchange_on_a_branch(self):
        inherited = [dict(role="user", content="earlier"), dict(role="assistant", content="initial")]
        later = dict(status="completed", message="latest", answer="latest result")
        attempts = [dict(status="cancelled"), dict(status="failed")] * 7
        history = ledger.history({"_context": inherited}, [later] + attempts)
        self.assertEqual([m["content"] for m in history], ["earlier", "initial", "latest", "latest result"])
        self.assertEqual(len(ledger.history({"_context": inherited}, [later] * 20 + attempts)), 24)

    def test_pause_committing_during_open_gate_does_not_charge_a_call(self):
        self.connect()
        ref = self.api("send", **FIRST)
        key = {k: ref[k] for k in ("conversation", "id")}
        gate = self.manager.chats.gates[ref["id"]]
        wait = gate.wait
        save = self.db.save
        armed, release, observed, blocked = Event(), Event(), Event(), Event()

        def race(*args, **kwargs):
            current = self.manager.state["_chats"][ref["conversation"]]["turns"][-1]
            if not armed.is_set() and current["nodes"][0]["status"] == "executing":
                armed.set()
                if not release.wait(3):
                    raise AssertionError("Pause did not begin")
                result = wait(*args, **kwargs)
                observed.set()
                return result
            if armed.is_set() and not gate.is_set():
                blocked.set()
            return wait(*args, **kwargs)

        def saving(state):
            turn = state["_chats"][ref["conversation"]]["turns"][-1]
            if turn["paused"] and not release.is_set():
                release.set()
                self.assertTrue(observed.wait(3))
            return save(state)

        self.complete.reset_mock()
        with patch.object(gate, "wait", side_effect=race), patch.object(self.db, "save", side_effect=saving), \
                ThreadPoolExecutor(max_workers=1) as pool:
            driven = pool.submit(self.drive)
            try:
                self.assertTrue(armed.wait(3))
                self.api("pause", **key)
                self.assertTrue(blocked.wait(2))
                self.assertEqual(self.api("progress", **key)["calls"], 0)
                self.complete.assert_not_called()
            finally:
                self.api("resume", **key)
            driven.result(timeout=6)
        self.assertEqual(self.api("progress", **key)["status"], "completed")

    def test_provisional_answer_not_in_journal_or_mcp(self):
        self.connect()
        started, release = Event(), Event()

        def infer(role, client):
            client.on_usage(10, 3)
            if role == "planner":
                self.assertIsNone(client.on_delta)
                return '{"agents":[]}'
            self.assertEqual(role, "assistant")
            client.on_delta("Partial content")
            started.set()
            self.assertTrue(release.wait(3))
            client.on_delta(" here")
            return "Partial content here"

        self.measure(infer)
        ref = self.api("send", **FIRST)
        key = {n: ref[n] for n in ("conversation", "id")}
        with ThreadPoolExecutor(max_workers=1) as workers:
            task = workers.submit(self.drive)
            try:
                self.assertTrue(started.wait(3))
                turn = self.api("progress", **key)
                self.assertEqual(turn["preview"], "Partial content")
                self.assertFalse(turn["answer"])
                self.assertEqual(turn, self.api("state", conversation=key["conversation"])["conversation"]["turns"][-1])
                self.assertNotIn("Partial content", repr(self.db.data))
                self.assertNotIn("Partial content", repr(self.host.call_tool("pachyderm_chat_inspect", key)))
                with self.assertRaises(model.Rejected):
                    self.manager.api(model.CLIENT, "chat_progress", key)
            finally:
                release.set()
            task.result()
        done = self.api("progress", **key)
        self.assertEqual(done["preview"], "")
        self.assertEqual(done["answer"], "Partial content here")
        self.assertEqual(done["usage"], dict(input_tokens=20, output_tokens=6, reported=2, calls=2,
                                             cost_usd=82 / 1_000_000))
        self.assertEqual(done["calls"], 2)
        for node in done["nodes"]:
            self.assertEqual(node["usage"]["calls"], 1)
            self.assertLessEqual(done["created_at"], node["started_at"])
            self.assertLessEqual(node["started_at"], node["finished_at"])
            self.assertLessEqual(node["finished_at"], done["finished_at"])
        self.assertFalse(self.manager.chats.previews)

    def test_failed_stream_clears_preview_and_counts_missing_usage(self):
        self.connect()

        def infer(role, client):
            if role == "planner":
                client.on_usage(11, 4)
                return '{"agents":[]}'
            client.on_delta("Discard this")
            raise ProviderError("Interrupted response.")

        self.measure(infer)
        ref = self.api("send", **FIRST)
        self.drive()
        turn = self.api("progress", conversation=ref["conversation"], id=ref["id"])
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["usage"], dict(input_tokens=11, output_tokens=4, reported=1, calls=2, cost_usd=None))
        self.assertNotIn("Discard this", repr((turn, self.db.data)))
        self.assertFalse(self.manager.chats.previews)

    def test_pinned_agent_logs_and_cost_after_profile_switch(self):
        self.enterContext(patch.object(sandbox, "available", return_value=True))
        self.connect(autonomous=True, code=True)
        run = self.enterContext(patch.object(sandbox, "run", return_value=dict(
            stdout="12", stderr="warning", files={"report.txt": "12"}, exit_code=0, sandbox="guest-id")))
        author = next(a for a in self.api("state")["agents"] if a["name"] == "analyst")
        agent = dict(name=author["name"], revision=author["revision"])
        answers = iter([json.dumps({"tool": "run_python", "arguments": {"code": "print(12)"}}),
                        '{"answer":"12"}', "Twelve"])

        def infer(role, client):
            self.assertIn(role, ("analyst", "assistant"))
            self.assertEqual(client._model, CONNECTION["model"])
            client.on_usage(1, 2)
            return next(answers)

        self.measure(infer)
        ref = self.api("send", agents=[agent], **FIRST)
        self.connect(name="Changed", model="different", input_price=0, output_price=0)
        self.drive()
        key = {n: ref[n] for n in ("conversation", "id")}
        turn = self.api("progress", **key)
        self.assertEqual(turn["status"], "completed", turn.get("error"))
        self.assertEqual(turn["agents"], [agent])
        self.assertEqual(turn["usage"]["cost_usd"], 48 / 1_000_000)
        self.assertEqual(turn["nodes"][1]["logs"], ["stdout · 12", "stderr · warning"])
        self.assertEqual(turn["nodes"][1]["usage"]["calls"], 2)
        self.assertNotIn("warning", repr(self.host.call_tool("pachyderm_chat_inspect", key)))
        self.assertNotIn(SECRET, repr((turn, self.db.data)))
        self.assertNotIn("_checkpoint", turn)
        run.assert_called_once()
