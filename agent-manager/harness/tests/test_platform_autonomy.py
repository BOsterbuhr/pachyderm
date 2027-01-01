"""End-to-end model chat control tests with in-memory inference, sandbox and PFS."""
import json
from threading import Event
import unittest
from unittest.mock import patch

from pach_harness import platform_autonomy as autonomy, platform_chat_sandbox as sandbox, platform_model as model
from pach_harness.platform_provider import Provider, ProviderError
from test_platform_conversations import CONNECTION, FIRST, SECRET, ConversationHarness


PLAN = json.dumps({"agents": [{"name": "writer", "task": "Create a report", "needs": []}]})
RUN = json.dumps({"tool": "run_python", "arguments": {"code": "print(2 + 3)"}})
REPORT = "Synthetic result · π\n"
RESULT = dict(stdout="5\n", stderr="", exit_code=0, files={"report.txt": REPORT}, sandbox="test-guest")


def delegate(when="success"):
    return json.dumps(dict(answer="Draft", memory="Keep the short format",
                           delegate=dict(name="reviewer", task="Check the result", when=when)))


class ToolTests(unittest.TestCase):
    def test_tool_catalog_is_scoped_and_checks_cancellation(self):
        cancel = Event()
        settings = autonomy.options({"autonomous": True}, "")
        host = autonomy.Tools(settings, {"draft": "first"}, "Keep it short", self.fail, cancel, lambda _: None)
        self.assertEqual({t["name"] for t in host.catalog},
                         {"recall", "ask_parent", "read_file", "write_file", "list_files"})
        self.assertEqual(host.call("read_file", {"name": "draft"})["text"], "first")
        self.assertEqual(host.call("recall", {})["memory"], "Keep it short")
        for tool, args in (("run_python", {"code": "print(1)"}), ("run_shell", {"code": "echo test"}),
                           ("pachctl_create_pipeline", {}), ("write_file", {"name": "../bad", "text": "no"}),
                           ("read_file", {"name": "draft", "project": "other"})):
            self.assertIn("error", host.call(tool, args))
        cancel.set()
        self.assertIn("error", host.call("write_file", {"name": "draft", "text": "second"}))
        self.assertEqual(host.files, {"draft": "first"})

    def test_clarification_self_correction_and_shell_logs(self):
        plan = json.loads(PLAN)["agents"][0]
        requests, events = [], []
        replies = iter(["bad action", '{"tool":"ask_parent","arguments":{"question":"Which format?"}}',
                        "Use plain text", '{"tool":"run_shell","arguments":{"code":"echo 5"}}',
                        '{"answer":"Finished"}'])

        def complete(role, messages):
            requests.append((role, json.loads(messages[-1]["content"])))
            return next(replies)

        with patch.object(sandbox, "available", return_value=True), patch.object(
                sandbox, "run", return_value=RESULT) as run:
            settings = autonomy.options(dict(autonomous=True, code=True, retries=1, sandbox_timeout=55), "")
            result = autonomy.specialist(plan, {}, "", {}, settings, FIRST["message"], [], Event(),
                                         events.append, complete, True)
        self.assertEqual([r for r, _ in requests], ["writer", "writer", "planner", "writer", "writer"])
        self.assertEqual(requests[2][1]["question"], "Which format?")
        self.assertIn("Use plain text", str(requests[3][1]["observations"]))
        self.assertEqual(run.call_args.args[:3], ("shell", "echo 5", {}))
        self.assertEqual(run.call_args.kwargs["timeout"], 55)
        self.assertEqual(result.workspace, {"report.txt": REPORT})
        self.assertEqual(result.files["step-02.sh"], "echo 5")
        self.assertEqual(result.files["step-02.stdout.txt"], "5\n")
        self.assertEqual(result.files["step-02.stderr.txt"], "")
        self.assertEqual([e["tool"] for e in json.loads(result.files["activity.json"])],
                         ["ask_parent", "run_shell"])

    def test_limit_denies_more_delegation_or_a_last_step_tool(self):
        plan = json.loads(PLAN)["agents"][0]
        settings = autonomy.options(dict(autonomous=True, steps=1, retries=0), "")
        for reply in (delegate(), '{"tool":"write_file","arguments":{"name":"last","text":"x"}}'):
            with self.assertRaises(ProviderError):
                autonomy.specialist(plan, {}, "", {}, settings, FIRST["message"], [], Event(),
                                    self.fail, lambda *_: reply, False)

    def test_role_model_selection_is_per_call_and_protected_by_configuration(self):
        settings = autonomy.options(dict(CONNECTION, autonomous=True, models={"writer": "other"}), SECRET)
        provider = Provider(CONNECTION["endpoint"], CONNECTION["model"], SECRET)
        cancel = Event()
        writer = provider.for_role("writer", settings, cancel)
        reviewer = provider.for_role("reviewer", settings, cancel)
        self.assertEqual(writer._model, "other")
        self.assertEqual(reviewer._model, CONNECTION["model"])
        self.assertEqual(provider._model, CONNECTION["model"])
        for options in ({"autonomous": True, "mounted": True, "models": {"writer": "other"}},
                        {"autonomous": True, "models": {"writer": SECRET}}, {"budget": True},
                        {"depth": 4}, {"timeout": 3601}, {"steps": 0}, {"code": True}):
            with self.assertRaises(model.Rejected):
                autonomy.options(dict(CONNECTION, **options), SECRET)


class AutonomyTests(ConversationHarness):
    def setUp(self):
        super().setUp()
        self.enabled = self.enterContext(patch.object(sandbox, "available", return_value=True))
        self.guest = self.enterContext(patch.object(sandbox, "run", return_value=RESULT))

    def connect(self, **settings):
        connection = dict(CONNECTION, autonomous=True, code=True, budget=24, steps=6, retries=1,
                          depth=2, timeout=1200, sandbox_timeout=60, models={"writer": "other"})
        connection.update(settings)
        return self.api("connect", **connection)["connection"]

    def turn(self, ref):
        c = self.api("state", conversation=ref["conversation"])["conversation"]
        return next(t for t in c["turns"] if t["id"] == ref["id"])

    def test_delegate_republishes_verified_files_once_and_persists_memory(self):
        self.connect()
        calls = []

        def respond(messages, tokens, **kwargs):
            if len(messages) == 1:
                return "OK"
            system = messages[0]["content"]
            if system.startswith("Plan "):
                return PLAN
            packet = json.loads(messages[-1]["content"])
            calls.append((system, packet))
            if system.startswith("You are the writer specialist."):
                if packet["message"] == "Next request":
                    return json.dumps({"answer": "Edited"})
                return delegate() if packet["observations"] else RUN
            if system.startswith("You are the reviewer specialist."):
                return json.dumps({"answer": "Checked"})
            return "Final response"

        self.complete.side_effect = respond
        first = self.api("send", **FIRST)
        self.drive()
        turn = self.turn(first)
        self.assertEqual(turn["status"], "completed", turn["error"])
        self.assertEqual(turn["answer"], "Final response")
        self.assertEqual(turn["round"], 2)
        self.assertTrue(turn["events"])
        nodes = {n["name"]: n for n in turn["nodes"]}
        self.assertEqual(nodes["reviewer"]["needs"], ["writer"])
        self.assertEqual(nodes["writer"]["model"], "other")
        self.assertIn("report.txt", nodes["writer"]["files"])
        self.guest.assert_called_once()
        self.assertEqual(self.guest.call_args.args[:2], ("python", "print(2 + 3)"))
        self.assertEqual(len([s for s, _ in calls if s.startswith("You are the writer specialist.")]), 2)
        reviewer, = [p for s, p in calls if s.startswith("You are the reviewer specialist.")]
        self.assertEqual(reviewer["inputs"]["writer"], "Draft")
        writer = nodes["writer"]["pipeline"]
        copies = [(key, data) for key, data in self.cli.files.items()
                  if key.startswith(writer + "@") and key.endswith(":/artifacts/report.txt")]
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(data == REPORT.encode() for _, data in copies))
        self.assertEqual(len(self.cli.history), 3)  # One message and two dispatches.
        self.assertEqual(len({row["description"] for row in self.cli.history}), 3)
        self.assertEqual(sum(r["pipeline"] == nodes["planner"]["pipeline"] for r in self.cli.requests), 1)
        for value in (self.db.data, self.cli.files, self.cli.requests, self.guest.call_args, calls):
            self.assertNotIn(SECRET, repr(value))
        self.assertEqual(first, self.api("send", **FIRST))
        self.assertFalse(self.queued)
        self.restart()
        self.connect()
        second = self.api("send", conversation=first["conversation"], request_id="next", message="Next request")
        self.drive()
        self.assertEqual(self.turn(second)["status"], "completed")
        next_packet, = [p for s, p in calls if s.startswith("You are the writer specialist.")
                        and p["message"] == "Next request"]
        self.assertIn("Keep the short format", str(next_packet["memory"]))
        self.assertIn("report.txt", next_packet["files"])
        self.guest.assert_called_once()

    def test_failure_condition_does_not_delegate_after_success(self):
        self.connect()
        self.complete.side_effect = [PLAN, RUN, delegate("failure"), "Done"]
        ref = self.api("send", **FIRST)
        self.drive()
        turn = self.turn(ref)
        self.assertEqual(turn["status"], "completed", turn["error"])
        self.assertNotIn("reviewer", [n["name"] for n in turn["nodes"]])
        self.assertEqual(len(self.cli.history), 2)

    def test_assistant_replans_after_corrected_plan_without_replaying_sandbox(self):
        self.connect()
        self.complete.side_effect = [
            "bad plan", PLAN, RUN, '{"answer":"Draft"}',
            '{"delegate":{"name":"editor","task":"Improve the draft"}}',
            '{"answer":"Edited"}', "Edited response",
        ]
        ref = self.api("send", **FIRST)
        self.drive()
        turn = self.turn(ref)
        self.assertEqual(turn["answer"], "Edited response", turn["error"])
        self.assertEqual(turn["round"], 2)
        self.assertEqual(turn["calls"], 7)
        self.assertEqual(len(turn["rounds"]), 1)
        self.assertEqual(turn["nodes"][-2]["name"], "editor")
        self.assertEqual(turn["nodes"][-2]["needs"], ["writer"])
        self.assertEqual(turn["nodes"][-1]["needs"], ["editor"])
        self.guest.assert_called_once()

    def test_call_budget_includes_planner_and_follow_up(self):
        self.connect(budget=3)
        self.complete.reset_mock()
        self.complete.side_effect = [PLAN, RUN, json.dumps({"answer": "Draft"}), "Unexpected synthesis"]
        ref = self.api("send", **FIRST)
        self.drive()
        turn = self.turn(ref)
        self.assertEqual(turn["status"], "failed")
        self.assertLessEqual(self.complete.call_count, 3)
        self.assertEqual(turn["budget"], 3)
        self.assertEqual(turn["calls"], self.complete.call_count)
        self.assertIn("budget", turn["error"].lower())
        self.assertEqual(turn["answer"], "")

    def test_cancel_before_start_fences_work_and_retry_uses_a_new_commit(self):
        connection = self.connect()
        first = self.api("send", **FIRST)
        ref = dict(id=first["id"], conversation=first["conversation"])
        self.api("cancel", **ref)
        self.drive()
        self.assertEqual(self.turn(first)["status"], "cancelled")
        self.assertFalse(self.cli.writes)
        self.guest.assert_not_called()
        retry = dict(**ref, request_id="retry-1", revision=connection["revision"])
        with self.assertRaises(model.Rejected):
            self.api("retry", **dict(retry, revision="0" * 32))
        self.complete.side_effect = [PLAN, json.dumps({"answer": "Done"}), "Retry answer"]
        second = self.api("retry", **retry)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["conversation"], second["conversation"])
        self.assertEqual(second, self.api("retry", **retry))
        self.assertEqual(len(self.queued), 1)
        self.drive()
        self.assertEqual(self.turn(first)["status"], "cancelled")
        self.assertEqual(self.turn(second)["answer"], "Retry answer")
        self.assertEqual(len(self.cli.history), 2)

    def test_mcp_cancellation_signals_live_sandbox_and_discards_late_result(self):
        self.connect()
        self.complete.side_effect = [PLAN, RUN, '{"answer":"Late"}', "Must never be returned"]
        first = self.host.call_tool("pachyderm_chat_send", FIRST)
        ref = dict(id=first["id"], conversation=first["conversation"])
        signals = []

        def cancel_guest(language, code, files, cancel, timeout):
            receipt = self.host.call_tool("pachyderm_chat_cancel", ref)
            signals.append((receipt["status"], cancel.is_set()))
            return RESULT

        self.guest.side_effect = cancel_guest
        self.drive()
        self.assertEqual(signals, [("cancelling", True)])
        turn = self.host.call_tool("pachyderm_chat_inspect", ref)
        self.assertEqual(turn["status"], "cancelled")
        self.assertEqual(turn["calls"], 2)
        self.assertEqual(turn["answer"], "")
        self.assertFalse(any(p.endswith("artifacts/report.txt") for p in self.cli.files))
        self.assertFalse(self.manager.chats.active)

    def test_mcp_retry_after_restart_requires_explicit_request(self):
        self.connect()
        first = self.host.call_tool("pachyderm_chat_send", FIRST)
        ref = dict(id=first["id"], conversation=first["conversation"])
        self.queued.clear()
        self.restart()
        self.assertEqual(self.turn(first)["status"], "interrupted")
        self.assertFalse(self.queued)
        self.connect()
        self.complete.side_effect = [PLAN, '{"answer":"Completed"}', "Verified"]
        command = dict(ref, request_id="manual-retry")
        retry = self.host.call_tool("pachyderm_chat_retry", command)
        self.assertEqual(retry, self.host.call_tool("pachyderm_chat_retry", command))
        self.drive()
        self.assertEqual(self.turn(retry)["retry_of"], ref["id"])
        self.assertEqual(self.turn(retry)["answer"], "Verified")
        self.assertEqual(self.turn(first)["status"], "interrupted")
        self.assertFalse(self.queued)


if __name__ == "__main__":
    unittest.main()
