import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.engine import Harness
from pach_harness.fixture import FixtureModel
from pach_harness.manager import SimulationManager, STAGING
from pach_harness.models import ChatModel
from pach_harness.store import Store
from pach_harness.tools import demo_tools


class Sessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sessions.db"
        self.restart()

    def restart(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.h = Harness(self.store, FixtureModel(), demo_tools(), SimulationManager(),
                         profile="offline")
        self.rid = self.h.start("ticket", "Review cart", staging=True)

    def test_resume_reject_then_review(self):
        first = self.h.advance(self.rid)
        self.assertEqual(first["status"], "awaiting_review")
        stale = first["pending"]["digest"]
        self.store.close()
        self.restart()
        self.assertEqual(first, self.h.advance(self.rid))
        self.h.review(self.rid, stale, allow=True, submitted=dict(STAGING, cluster="prod-01"))
        second = self.h.advance(self.rid)
        with self.assertRaises(ValueError):
            self.h.review(self.rid, stale, allow=True)
        self.h.review(self.rid, second["pending"]["digest"], allow=True)
        end = self.h.advance(self.rid)
        self.assertEqual(end["status"], "complete")
        events = self.store.events(self.rid)
        self.assertEqual([e["seq"] for e in events], list(range(1, 10)))
        self.assertEqual([e["decision"] for e in events if e["event"] == "review"],
                         ["invalidated", "simulated"])
        self.assertEqual(events[6]["external_writes"], 0)
        self.assertEqual(self.h.advance(self.rid), end)
        self.assertEqual(events, self.store.events(self.rid))
        with self.assertRaises(ValueError):
            self.h.review(self.rid, second["pending"]["digest"], allow=True)

    def test_model_cannot_self_approve(self):
        with patch.object(self.h.model, "next_step",
                          return_value={"kind": "complete", "output": "ok", "approve": True}):
            self.assertEqual(self.h.advance(self.rid)["status"], "failed")

    def test_runner_cannot_expand_scope(self):
        for _ in range(3):
            self.h.step(self.rid)
        proposal = {"kind": "propose", "action": dict(STAGING, replicas=6)}
        with patch.object(self.h.model, "next_step", return_value=proposal):
            self.assertEqual(self.h.advance(self.rid)["status"], "failed")
        self.assertNotIn("proposed", [e["event"] for e in self.store.events(self.rid)])

    def test_no_nested_delegation(self):
        self.h.step(self.rid)
        self.h.step(self.rid)
        with patch.object(self.h.model, "next_step",
                          return_value={"kind": "delegate", "agent": "runner", "task": "loop"}):
            self.assertEqual(self.h.advance(self.rid)["status"], "failed")

    def test_suspend_invalidates_pending(self):
        p = self.h.advance(self.rid)["pending"]
        self.h.suspend(self.rid)
        self.assertEqual(self.h.advance(self.rid)["status"], "suspended")
        with self.assertRaises(ValueError):
            self.h.review(self.rid, p["digest"], allow=True)
        self.h.reopen(self.rid)
        new = self.h.advance(self.rid)
        self.assertEqual(new["status"], "awaiting_review")
        self.assertNotEqual(p["digest"], new["pending"]["digest"])
        with self.assertRaises(ValueError):
            self.h.review(self.rid, p["digest"], allow=True)

    def test_refusal_or_truncated_content_does_not_complete(self):
        m = ChatModel("https://example.invalid/v1/chat/completions", "model")
        for reason, extra in (("length", {}), ("stop", {"refusal": "declined"}),
                              ("stop", {"tool_calls": [{"name": "ignored"}]})):
            message = {"content": '{"kind":"complete","output":"partial"}', **extra}
            choice = {"message": message, "finish_reason": reason}
            with patch.object(m, "_post", return_value=json.dumps({"choices": [choice]}).encode()):
                with self.assertRaises(RuntimeError):
                    m.next_step({"allowed": ["complete"]})

    def test_denial_ends_case(self):
        p = self.h.advance(self.rid)["pending"]
        self.h.review(self.rid, p["digest"], allow=False)
        self.assertEqual(self.h.advance(self.rid)["status"], "denied")

    def test_budget_includes_child(self):
        rid = self.h.start("short", "review", staging=True, limit=2)
        self.assertEqual(self.h.advance(rid)["status"], "exhausted")

    def test_provider_adapter_drives_loop(self):
        def reply(step):
            return json.dumps({"choices": [{"message": {"content": json.dumps(step)}}]}).encode()
        responses = [reply({"kind": "delegate", "agent": "runner", "task": "Summarize"}),
                     reply({"kind": "complete", "output": "Summary"}),
                     reply({"kind": "complete", "output": "Final"})]
        self.h.model = ChatModel("https://example.invalid/v1/chat/completions", "model")
        with patch.object(self.h.model, "_post", side_effect=responses) as transport:
            self.assertEqual(self.h.advance(self.rid)["output"], "Final")
            self.assertEqual(transport.call_count, 3)

    def test_invalid_tool_args_stop(self):
        with patch.object(self.h.model, "next_step",
                          return_value={"kind": "tool", "name": "read_ticket", "args": {"x": 1}}):
            self.assertEqual(self.h.advance(self.rid)["status"], "failed")

    def test_exception_text_is_not_recorded(self):
        with patch.object(self.h.model, "next_step", side_effect=RuntimeError("secret-test-value")):
            self.assertEqual(self.h.advance(self.rid)["status"], "failed")
        self.assertNotIn("secret-test-value", str(self.store.events(self.rid)))
