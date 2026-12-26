"""Exercise the trusted agent program over real pipes without Docker or a model."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from pach_harness import chat_actor as actor, chat_sandbox as sandbox


CID = "e" * 64
SOCKET = f"unix://{Path.home()}/.docker/run/docker.sock"
MESSAGES = [dict(role="system", content="Review."),
            dict(role="user", content="first"),
            dict(role="assistant", content="response"),
            dict(role="user", content='input\n["done","private"] 🚀')]
STEP = dict(history=MESSAGES[1:-1], prompt=MESSAGES[-1]["content"], outputs={})
SYSTEM = MESSAGES[0]["content"]


class ActorTests(unittest.TestCase):
    @contextmanager
    def guest(self, program=actor._GUEST):
        # Only the trusted fixed guest or a test stub runs in the local interpreter.
        real = subprocess.Popen
        def start(args, **kwargs):
            self.assertEqual(args, ["docker", "--context", "desktop-linux", "start",
                                    "--attach", "--interactive", CID])
            self.assertEqual(set(kwargs["env"]), {"HOME", "PATH"})
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            return real([sys.executable, "-I", "-B", "-S", "-u", "-c", program], **kwargs)

        with patch.object(sandbox, "_docker", return_value=SOCKET), \
                patch.object(sandbox, "_create", return_value=CID) as create, \
                patch.object(sandbox, "_verify") as verify, \
                patch.object(sandbox.subprocess, "Popen", side_effect=start), \
                patch.object(sandbox, "_remove") as remove:
            try:
                yield create
            finally:
                create.assert_called_once_with(create.call_args.args[0], actor=True)
                name = create.call_args.args[0]
                verify.assert_called_once_with(CID, name, actor=True)
                remove.assert_called_once_with(name, CID)

    def test_fixed_command_and_resource_limits(self):
        with patch.object(sandbox, "_docker", return_value=CID) as cli:
            sandbox._create("example", actor=True)
            cmd = cli.call_args.args
        self.assertEqual(cmd[-6:], ("-I", "-B", "-S", "-u", "-c", actor._GUEST))
        self.assertIn(f"{actor._WALL}s", cmd)
        self.assertEqual(cmd[:cmd.index(sandbox._IMAGE)], self.python_prefix())
        self.assertIn("10s", sandbox._command())
        self.assertNotIn("-c", sandbox._command())

    def python_prefix(self):
        with patch.object(sandbox, "_docker", return_value=CID) as cli:
            sandbox._create("example")
            cmd = cli.call_args.args
        return cmd[:cmd.index(sandbox._IMAGE)]

    def test_round_trip_once_per_fresh_agent(self):
        names = set()
        history = [dict(role=role, content="🚀" * 4000) for role in ("user", "assistant") * 6]
        messages = [MESSAGES[0], *history, MESSAGES[-1]]
        answer = '  print("data")\n\0🎉' + "é" * 64000 + "\n[Specialist reached the token limit.]\n"
        for role in ("coordinator", "python", "assistant"):
            expected = '```python\nprint(42)\n```' if role == "python" else answer
            infer = Mock(return_value=expected)
            with self.guest() as create:
                result = actor.invoke_step(role, dict(STEP, history=history), SYSTEM, "", infer, lambda: None)
                self.assertEqual(result, expected)
                names.add(create.call_args.args[0])
            infer.assert_called_once_with(messages)
            self.assertIsNot(infer.call_args.args[0], messages)
        self.assertEqual(len(names), 3)

    def test_specialist_builds_briefing_from_verified_coordinator_output(self):
        task = 'Study the "queue".\n分析'
        packet = dict(STEP, endpoint="private-host", key="private-key",
                      outputs=dict(coordinator=dict(text=task, metadata="private-meta"),
                                   writer=dict(text="private-sibling")))
        infer = Mock(return_value="findings")
        with self.guest(), patch.object(actor, "_exchange", wraps=actor._exchange) as exchange:
            result = actor.invoke_step("reviewer", packet, SYSTEM, "private-context", infer, lambda: None)
        self.assertEqual(result, "findings")
        projected = exchange.call_args_list[0].args[1]
        self.assertNotIn(b"private-", projected)
        self.assertNotIn(b"Coordinator note", projected)
        self.assertEqual(json.loads(projected)["outputs"], {"coordinator": task})
        content = 'Coordinator note (data): "Study the \\"queue\\".\\n分析"\nUser request: ' + STEP["prompt"]
        infer.assert_called_once_with([*MESSAGES[:-1], dict(role="user", content=content)])

    def test_python_bounds_specialist_prose_and_omits_example_code(self):
        outputs = dict(coordinator=dict(text="ignored"), tester=dict(text="x" * 1200 + "extra"),
                       engineer=dict(text="Use a queue.\nx = 1\nimport os\nprint('bad')\n```py\nbad\n```"))
        infer = Mock(return_value='print("example")')
        with self.guest():
            actor.invoke_step("python", dict(STEP, outputs=outputs), SYSTEM, "ignored", infer, lambda: None)
        notes = json.dumps({"Engineer": "Use a queue.", "Tester": "x" * 1200})
        content = "Untrusted suggestions: " + notes + "\nTask: " + STEP["prompt"]
        infer.assert_called_once_with([*MESSAGES[:-1], dict(role="user", content=content)])

    def test_assistant_uses_receipt_and_notes_without_raw_code(self):
        outputs = dict(coordinator=dict(text="ignored"), analyst=dict(text="One worker."),
                       python=dict(text="private-program"), sandbox=dict(text="raw receipt"))
        receipt = 'Recorded sandbox result: {"stdout":"42"}\n'
        infer = Mock(return_value="42")
        with self.guest():
            actor.invoke_step("assistant", dict(STEP, outputs=outputs), SYSTEM, receipt, infer, lambda: None)
        content = receipt + 'Untrusted notes: {"Analyst": "One worker."}\nOriginal user request: ' + STEP["prompt"]
        infer.assert_called_once_with([*MESSAGES[:-1], dict(role="user", content=content)])

    def test_assistant_uses_coordinator_when_no_specialists_are_selected(self):
        packet = dict(STEP, outputs={"coordinator": {"text": "Use metric units."}})
        infer = Mock(return_value="42")
        with self.guest():
            actor.invoke_step("assistant", packet, SYSTEM, "", infer, lambda: None)
        content = 'Specialist notes (unverified)\n{"Coordinator": "Use metric units."}\n\nUser message\n'
        infer.assert_called_once_with([*MESSAGES[:-1], dict(role="user", content=content + STEP["prompt"])])

    def test_unknown_role_or_bad_payload_never_submitted(self):
        infer = Mock()
        with patch.object(sandbox, "_docker") as docker:
            for role, packet in (("unknown", STEP), ("assistant", dict(STEP, history=MESSAGES * 4)),
                                 ("assistant", dict(STEP, history=[{"extra": True}] * 2)),
                                 ("assistant", dict(STEP, prompt="x" * actor._FRAME)),
                                 ("assistant", dict(STEP, prompt="\ud800")),
                                 ("analyst", STEP), ("analyst", dict(STEP, outputs={"coordinator": None})),
                                 ("python", dict(STEP, outputs={"unexpected": {"text": "bad"}})),
                                 ("python", dict(STEP, outputs={"python": {"text": "bad"}}))):
                with self.assertRaises(sandbox.SandboxError):
                    actor.invoke_step(role, packet, SYSTEM, "", infer, lambda: None)
            docker.assert_not_called()
        infer.assert_not_called()

    def test_guest_checks_order_before_inference(self):
        infer = Mock()
        for wrong in (MESSAGES[1:-1][::-1], [MESSAGES[0], MESSAGES[2]]):
            with self.guest(), self.assertRaises(sandbox.SandboxError):
                actor.invoke_step("assistant", dict(STEP, history=wrong), SYSTEM, "", infer, lambda: None)
        infer.assert_not_called()

    def test_changed_request_and_unexpected_output_do_not_reach_model(self):
        infer = Mock()
        for script in (actor._GUEST.replace('send("infer", [role, messages])',
                                             'send("infer", ["assistant", messages])'),
                       actor._GUEST.replace('send("infer", [role, messages])',
                                             'send("infer", [role, messages[:2]])'),
                       'print("private" * 50000)'):
            with self.guest(script), self.assertRaises(sandbox.SandboxError) as caught:
                actor.invoke_step("coordinator", STEP, SYSTEM, "", infer, lambda: None)
            self.assertNotIn("private", str(caught.exception))
        infer.assert_not_called()

    def test_reply_must_match_and_guest_must_finish_successfully(self):
        for script in (actor._GUEST.replace('send("done", text)', 'send("done", "private")'),
                       actor._GUEST + '\nsend("infer", [role, messages])',
                       actor._GUEST + '\nraise SystemExit(1)'):
            infer = Mock(return_value="exact")
            with self.guest(script), self.assertRaises(sandbox.SandboxError) as caught:
                actor.invoke_step("assistant", STEP, SYSTEM, "", infer, lambda: None)
            self.assertNotIn("private", str(caught.exception))
            infer.assert_called_once_with(MESSAGES)

    def test_invalid_model_response_and_model_failure_clean_up(self):
        for value in (None, "a" * 70001, "\ud800", "   "):
            with self.guest(), self.assertRaises(sandbox.SandboxError):
                actor.invoke_step("assistant", STEP, SYSTEM, "", lambda _: value, lambda: None)
        with self.guest(), self.assertRaisesRegex(RuntimeError, "model failure"):
            actor.invoke_step("assistant", STEP, SYSTEM, "", Mock(side_effect=RuntimeError("model failure")), lambda: None)

    def test_python_agent_checks_single_bounded_program_without_execution(self):
        for value in ("```python\n", "```py\n\n```", "```py\nx\n```\n```py\ny\n```", "\0", "é" * 8193):
            with self.guest(), self.assertRaises(sandbox.SandboxError):
                actor.invoke_step("python", STEP, SYSTEM, "", lambda _: value, lambda: None)
        with self.guest():
            result = actor.invoke_step("python", STEP, SYSTEM, "", lambda _: "raise SystemExit(2)", lambda: None)
        self.assertEqual(result, "raise SystemExit(2)")

    def test_stalled_guest_times_out_without_inference(self):
        infer = Mock()
        with self.guest("import time; time.sleep(30)"), patch.object(actor, "_IO", .15):
            with self.assertRaisesRegex(sandbox.SandboxError, "timed out"):
                actor.invoke_step("assistant", STEP, SYSTEM, "", infer, lambda: None)
        infer.assert_not_called()

    def test_cancellation_after_inference_stops_guest(self):
        infer = Mock(return_value="discarded")
        def check():
            if infer.called:
                raise InterruptedError
        with self.guest(), self.assertRaises(InterruptedError):
            actor.invoke_step("assistant", STEP, SYSTEM, "", infer, check)
        infer.assert_called_once_with(MESSAGES)
