"""Exercise the trusted agent program over real pipes without Docker or a model."""
from contextlib import contextmanager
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
        messages = MESSAGES + [dict(role="assistant", content="prior"),
                               dict(role="user", content="🚀" * 30000)]
        answer = '  print("data")\n\0🎉' + "é" * 64000 + "\n[Specialist reached the token limit.]\n"
        for role in ("coordinator", "analyst", "python", "assistant"):
            infer = Mock(return_value=answer)
            with self.guest() as create:
                self.assertEqual(actor.invoke(role, messages, infer, lambda: None), answer)
                names.add(create.call_args.args[0])
            infer.assert_called_once_with(messages)
            self.assertIsNot(infer.call_args.args[0], messages)
        self.assertEqual(len(names), 4)

    def test_unknown_role_or_bad_payload_never_submitted(self):
        infer = Mock()
        with patch.object(sandbox, "_docker") as docker:
            for role, messages in (("unknown", MESSAGES), ("assistant", MESSAGES * 4),
                                   ("planner", MESSAGES + [{"extra": True}]),
                                   ("planner", MESSAGES + [dict(role="user", content="x" * actor._FRAME)]),
                                   ("analyst", MESSAGES + [dict(role="user", content="\ud800")])):
                with self.assertRaises(sandbox.SandboxError):
                    actor.invoke(role, messages, infer, lambda: None)
            docker.assert_not_called()
        infer.assert_not_called()

    def test_guest_checks_order_before_inference(self):
        infer = Mock()
        for wrong in (MESSAGES[::-1], MESSAGES[:-1]):
            with self.guest(), self.assertRaises(sandbox.SandboxError):
                actor.invoke("analyst", wrong, infer, lambda: None)
        infer.assert_not_called()

    def test_changed_request_and_unexpected_output_do_not_reach_model(self):
        infer = Mock()
        for script in (actor._GUEST.replace('send("infer", [role, messages])',
                                             'send("infer", ["assistant", messages])'),
                       actor._GUEST.replace('send("infer", [role, messages])',
                                             'send("infer", [role, messages[:2]])'),
                       'print("private" * 50000)'):
            with self.guest(script), self.assertRaises(sandbox.SandboxError) as caught:
                actor.invoke("reviewer", MESSAGES, infer, lambda: None)
            self.assertNotIn("private", str(caught.exception))
        infer.assert_not_called()

    def test_reply_must_match_and_guest_must_finish_successfully(self):
        for script in (actor._GUEST.replace('send("done", text)', 'send("done", "private")'),
                       actor._GUEST + '\nsend("infer", [role, messages])',
                       actor._GUEST + '\nraise SystemExit(1)'):
            infer = Mock(return_value="exact")
            with self.guest(script), self.assertRaises(sandbox.SandboxError) as caught:
                actor.invoke("reviewer", MESSAGES, infer, lambda: None)
            self.assertNotIn("private", str(caught.exception))
            infer.assert_called_once_with(MESSAGES)

    def test_invalid_model_response_and_model_failure_clean_up(self):
        for value in (None, "a" * 70001, "\ud800"):
            with self.guest(), self.assertRaises(sandbox.SandboxError):
                actor.invoke("reviewer", MESSAGES, lambda _: value, lambda: None)
        with self.guest(), self.assertRaisesRegex(RuntimeError, "model failure"):
            actor.invoke("reviewer", MESSAGES, Mock(side_effect=RuntimeError("model failure")), lambda: None)

    def test_stalled_guest_times_out_without_inference(self):
        infer = Mock()
        with self.guest("import time; time.sleep(30)"), patch.object(actor, "_IO", .15):
            with self.assertRaisesRegex(sandbox.SandboxError, "timed out"):
                actor.invoke("editor", MESSAGES, infer, lambda: None)
        infer.assert_not_called()

    def test_cancellation_after_inference_stops_guest(self):
        infer = Mock(return_value="discarded")
        def check():
            if infer.called:
                raise InterruptedError
        with self.guest(), self.assertRaises(InterruptedError):
            actor.invoke("writer", MESSAGES, infer, check)
        infer.assert_called_once_with(MESSAGES)
