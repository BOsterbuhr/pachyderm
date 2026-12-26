"""Faults at the private host boundary. All gateway operations are doubles."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.live_shell import LiveOpenShell, LiveShellCancelled, LiveShellError

if __package__:
    from .test_live_shell import Gateway
else:
    from test_live_shell import Gateway


class AttemptTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.options = dict(cli=sys.executable, home=str(self.home), gateway="pam-pilot",
                            image="python@sha256:" + "a" * 64, attempt_id="b" * 32)
        self.gateway = Gateway()
        self.broker = self.restart()
        self.enterContext(patch("pach_harness.live_shell.time.sleep"))

    def restart(self, **override):
        shell = LiveOpenShell(**{**self.options, **override})
        shell._call = self.gateway
        return shell

    def intercept(self, operation, callback):
        def call(*args, **kwargs):
            result = self.gateway(*args, **kwargs)
            if args[:2] == operation:
                callback()
            return result

        self.broker._call = call

    def assert_no_relaunch(self):
        calls = len(self.gateway.calls)
        with self.assertRaisesRegex(LiveShellError, "do not resubmit"):
            self.restart().run(payload={"changed": True})
        self.assertEqual(len(self.gateway.calls), calls)

    def test_success_stores_only_metadata_and_never_relaunches(self):
        result = self.broker.run(source="print('synthetic-source')", payload={"input": "synthetic-data"})
        calls = len(self.gateway.calls)
        status = self.restart().status()
        self.assertEqual(status["phase"], "completed")
        self.assertEqual(status["outcome"], "succeeded")
        self.assertEqual(status["cleanup"], "confirmed")
        for key in ("sandbox", "sandbox_id", "step_sha256", "policy_sha256"):
            self.assertEqual(status[key], result[key])
        self.assertNotIn("nonce", status)
        self.assertEqual(self.restart().cancel(), status)
        self.assertEqual(self.restart().reconcile(), status)
        self.assertEqual(len(self.gateway.calls), calls)
        for path in self.home.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertNotIn(b"synthetic-", path.read_bytes())
        self.assert_no_relaunch()

    def test_gateway_unreachable_before_create(self):
        self.gateway.info["status"] = "offline"
        with self.assertRaises(LiveShellError):
            self.broker.run()
        status = self.restart().reconcile()
        self.assertEqual(status["outcome"], "not_started")
        self.assertEqual(status["cleanup"], "not_required")
        self.assertNotIn("sandbox create", self.gateway.operations())
        self.assert_no_relaunch()

    def test_cancel_during_preflight(self):
        self.intercept(("policy", "lint"), self.restart().cancel)
        with self.assertRaises(LiveShellCancelled):
            self.broker.run()
        self.assertNotIn("sandbox create", self.gateway.operations())
        state = self.restart().status()
        self.assertEqual(state["phase"], "cancelled")
        self.assertEqual(state["cleanup"], "not_required")
        self.assert_no_relaunch()

    def test_cancel_during_create_owner_reaps_before_any_exec(self):
        def interrupt():
            other = self.restart()
            with self.assertRaisesRegex(LiveShellError, "still active"):
                other.reconcile()
            self.assertTrue(other.cancel()["cancel_requested"])

        self.intercept(("sandbox", "create"), interrupt)
        with self.assertRaises(LiveShellCancelled):
            self.broker.run()
        self.assertNotIn("sandbox exec", self.gateway.operations())
        self.assertEqual(self.gateway.operations().count("sandbox delete"), 1)
        self.assertIsNone(self.gateway.item)
        state = self.restart().status()
        self.assertEqual(state["sandbox_id"], "opaque-1")
        self.assertEqual(state["outcome"], "not_started")
        self.assertEqual(state["cleanup"], "confirmed")
        self.assert_no_relaunch()

    def test_cancel_interrupts_local_cli_from_another_process(self):
        # The fake executable requests cancellation from its own process and
        # would keep working if the broker waited only for terminal stdout.
        cli = self.home / "test-cli"
        harness = str(Path(__file__).resolve().parents[1])
        cli.write_text(f"""#!{sys.executable}
import os, sys, time
sys.dont_write_bytecode = True
os.environ['HOME'] = {str(self.home.parent)!r}
sys.path.insert(0, {harness!r})
from pach_harness.live_shell import LiveOpenShell
LiveOpenShell(**{self.options!r}).cancel()
time.sleep(3)
open('continued', 'w').close()
""")
        cli.chmod(0o700)
        self.broker = LiveOpenShell(**{**self.options, "cli": cli})
        real_call = self.broker._call

        def call(*args, **options):
            if args[:2] == ("sandbox", "exec"):
                return real_call(*args, **options)
            return self.gateway(*args, **options)

        self.broker._call = call
        with self.assertRaises(LiveShellCancelled):
            self.broker.run()
        self.assertFalse((self.home / "continued").exists())
        state = self.restart().status()
        self.assertEqual(state["phase"], "cancelled")
        self.assertEqual(state["outcome"], "unknown")
        self.assertEqual(state["cleanup"], "confirmed")
        self.assertIsNone(self.gateway.item)
        self.assert_no_relaunch()

    def test_interrupt_outage_and_id_substitution(self):
        self.gateway.exec_result = KeyboardInterrupt()
        self.gateway.offline = True
        with self.assertRaisesRegex(LiveShellError, "recovery required"):
            self.broker.run()
        before = self.restart().status()
        self.assertTrue(before["cancel_requested"])
        self.assertEqual(before["outcome"], "unknown")
        self.assertEqual(before["cleanup"], "unknown")
        with self.assertRaisesRegex(LiveShellError, "inventory unavailable"):
            self.restart().reconcile()
        self.gateway.offline = False
        self.gateway.item["id"] = "replacement"
        with self.assertRaisesRegex(LiveShellError, "quarantined"):
            self.restart().reconcile()
        self.assertNotIn("sandbox delete", self.gateway.operations())
        self.gateway.item["id"] = before["sandbox_id"]
        final = self.restart().reconcile()
        self.assertEqual(final["cleanup"], "confirmed")
        self.assertEqual(final["outcome"], "unknown")
        self.assertEqual(final["phase"], "cancelled")
        self.assert_no_relaunch()

    def test_lost_create_requires_observed_and_approved_identity(self):
        self.gateway.lose_create = self.gateway.offline = True
        with self.assertRaisesRegex(LiveShellError, "recovery required"):
            self.broker.run()
        self.gateway.offline = False
        item = self.gateway.item
        self.gateway.item = None
        with self.assertRaisesRegex(LiveShellError, "creation unconfirmed"):
            self.restart().reconcile()
        self.gateway.item = dict(item, name=item["name"] + "-other")
        with self.assertRaisesRegex(LiveShellError, "creation unconfirmed"):
            self.restart().reconcile()
        self.gateway.item = dict(item, labels={"pam-attempt": "foreign"})
        with self.assertRaisesRegex(LiveShellError, "quarantined"):
            self.restart().reconcile()
        self.gateway.item = item
        with self.assertRaisesRegex(LiveShellError, "approval"):
            self.restart().reconcile(adopt_id=item["id"])
        status = self.restart().reconcile()
        self.assertEqual(status["cleanup"], "approval_required")
        self.assertEqual(status["candidate_id"], item["id"])
        self.assertIsNone(status["sandbox_id"])
        with self.assertRaisesRegex(LiveShellError, "approval"):
            self.restart().reconcile(adopt_id="wrong-id")
        self.gateway.item = dict(item, id="replacement")
        with self.assertRaisesRegex(LiveShellError, "quarantined"):
            self.restart().reconcile(adopt_id="replacement")
        self.assertNotIn("sandbox delete", self.gateway.operations())
        self.gateway.item = item
        final = self.restart().reconcile(adopt_id=item["id"])
        self.assertEqual(final["sandbox_id"], item["id"])
        self.assertEqual(final["cleanup"], "confirmed")
        self.assertEqual(final["outcome"], "not_started")
        self.assertEqual(self.restart().reconcile(), final)
        self.assertEqual(self.gateway.operations().count("sandbox delete"), 1)
        self.assertNotIn("sandbox exec", self.gateway.operations())
        self.assert_no_relaunch()

    def test_delete_reply_lost_then_absence_confirmed(self):
        def lose_delete():
            self.gateway.item = None
            raise LiveShellError("delete reply lost")

        self.intercept(("sandbox", "delete"), lose_delete)
        with self.assertRaisesRegex(LiveShellError, "recovery required"):
            self.broker.run()
        self.gateway.next_page = "unknown"
        with self.assertRaisesRegex(LiveShellError, "incomplete"):
            self.restart().reconcile()
        self.assertEqual(self.restart().status()["cleanup"], "unknown")
        self.gateway.next_page = ""
        final = self.restart().reconcile()
        self.assertEqual(final["cleanup"], "confirmed")
        self.assertEqual(final["outcome"], "unknown")
        self.assertEqual(self.gateway.operations().count("sandbox delete"), 1)
        self.assert_no_relaunch()

    def test_process_exit_leaves_recoverable_owned_id(self):
        # A real process exit skips all Python finally blocks. Only the double's
        # synthetic inventory survives alongside the private attempt record.
        program = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_live_shell import Gateway
from pach_harness.live_shell import LiveOpenShell
broker = LiveOpenShell(**json.loads(sys.argv[1]))
gateway = Gateway()
def call(*args, **kwargs):
    if args[:2] == ('sandbox', 'exec'):
        (broker.home / 'guest.json').write_text(json.dumps(gateway.item))
        os._exit(85)
    return gateway(*args, **kwargs)
broker._call = call
broker.run()
"""
        proc = subprocess.run([sys.executable, "-B", "-S", "-c", program, json.dumps(self.options)],
                              cwd=Path(__file__).resolve().parents[1], env={}, timeout=10)
        self.assertEqual(proc.returncode, 85)
        self.gateway.item = json.loads((self.home / "guest.json").read_text())
        state = self.restart().status()
        self.assertEqual(state["phase"], "executing")
        self.assertEqual(state["sandbox_id"], self.gateway.item["id"])
        self.assert_no_relaunch()
        final = self.restart().reconcile()
        self.assertEqual(final["cleanup"], "confirmed")
        self.assertEqual(final["outcome"], "unknown")
        self.assertNotIn("sandbox create", self.gateway.operations())
        self.assertNotIn("sandbox exec", self.gateway.operations())
        self.assertIsNone(self.gateway.item)

    def test_scope_and_record_integrity_required(self):
        self.gateway.offline = True
        with self.assertRaises(LiveShellError):
            self.broker.run()
        self.gateway.offline = False
        for override in (dict(gateway="pam-other"), dict(attempt_id="c"*32), dict(driver="vm"),
                         dict(image="python@sha256:" + "0"*64)):
            with self.assertRaises(LiveShellError):
                self.restart(**override).reconcile()
        self.gateway.profile["endpoint"] = self.gateway.info["server"] = "https://localhost:8443"
        with self.assertRaisesRegex(LiveShellError, "gateway changed"):
            self.restart().reconcile()
        marker, = self.home.glob("*.attempt")
        original = marker.read_bytes()
        marker.write_bytes(original.replace(b"opaque-1", b"opaque-2"))
        with self.assertRaisesRegex(LiveShellError, "scope mismatch"):
            self.restart().reconcile()
        marker.unlink()
        secret = self.home / "other"
        secret.write_bytes(original)
        marker.symlink_to(secret)
        with self.assertRaises(LiveShellError):
            self.restart().reconcile()
        self.assertEqual(secret.read_bytes(), original)
        self.assertNotIn("sandbox delete", self.gateway.operations())
        self.assert_no_relaunch()

    def test_legacy_lost_reply_requires_named_reap_and_pins_first_id(self):
        self.gateway.lose_create = True
        self.gateway.delay = True
        legacy = self.restart(attempt_id=None)
        with self.assertRaisesRegex(LiveShellError, "explicit reap"):
            legacy.run()
        self.assertNotIn("sandbox delete", self.gateway.operations())
        name = self.gateway.item["name"]
        with self.assertRaisesRegex(LiveShellError, "deletion unconfirmed"):
            legacy.reap(name)
        self.gateway.item["id"] = "different"
        with self.assertRaisesRegex(LiveShellError, "quarantined"):
            legacy.reap(name)
        self.assertEqual(self.gateway.operations().count("sandbox delete"), 1)

    def test_cancel_during_cleanup_discards_the_returned_result(self):
        self.intercept(("sandbox", "delete"), self.restart().cancel)
        with self.assertRaises(LiveShellCancelled):
            self.broker.run()
        final = self.restart().status()
        self.assertEqual(final["phase"], "cancelled")
        self.assertEqual(final["cleanup"], "confirmed")
        self.assertEqual(final["outcome"], "unknown")
        self.assert_no_relaunch()

    def test_no_ambient_recovery_or_cross_mode_deletion(self):
        for value in ("", "../other", "a" * 33, "A" * 32):
            with self.assertRaises(LiveShellError):
                self.restart(attempt_id=value)
        with self.assertRaises(LiveShellError):
            self.restart(attempt_id=None).reconcile()
        with self.assertRaises(LiveShellError):
            self.restart().reap("pam-" + "0"*15)
        self.assertFalse(self.gateway.calls)
