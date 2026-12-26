"""Run the real two-process drill against a private inert CLI, never a gateway."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import cancel_probe as drill
from pach_harness.live_shell import LiveShellError


_HARNESS = Path(__file__).resolve().parents[1]
# The foreign guest always appears in inventory. Its name shares the prefix
# with the allocated guest. The fake daemon rejects every non-exact delete.
_CLI = r"""
import json
from pathlib import Path
import sys
import time

assert sys.argv[1:5] == ["--gateway", "pam-vm", "--workspace", "default"]
args = sys.argv[5:]
op = " ".join(args[:2])
with open("calls", "a") as log:
    print(op, file=log)
profile = dict(name="pam-vm", endpoint="https://127.0.0.1:17671", type="local",
               auth="mtls", source="user", is_remote=False)
vm = dict(name="vm", capabilities=dict(driver_name="openshell-driver-vm", driver_version="0.1.10"))
guest = Path("allocated")
delay = Path("delayed")
if op == "--version":
    print("openshell 0.1.10")
    sys.exit(0)
if op == "gateway list":
    reply = [profile]
elif op == "gateway info":
    reply = dict(gateway="pam-vm", server=profile["endpoint"], auth=None,
                 version="0.1.10", status="healthy", compute_drivers=[vm])
elif op == "policy lint":
    reply = {}
elif op == "sandbox create":
    assert not guest.exists()
    label, nonce = args[args.index("--label") + 1].split("=")
    reply = dict(name=args[args.index("--name") + 1], id="owned-id", workspace="default",
                 labels={label: nonce}, phase="Ready", current_policy_version=1, revision=1,
                 restart_policy="never", policy_source="sandbox",
                 policy=json.loads(Path(args[args.index("--policy")+1]).read_text()))
    guest.write_text(json.dumps(reply))
elif op == "sandbox get":
    reply = json.loads(guest.read_text())
    assert args[2] == reply["name"]
elif op == "sandbox provider":
    reply = dict(providers=[], next_page_token="")
elif op == "sandbox exec":
    assert args[2] == json.loads(guest.read_text())["name"]
    request = json.load(sys.stdin)
    Path("step").write_text(json.dumps(request))
    time.sleep(4)
    reply = None
elif op == "sandbox list":
    guests = [dict(name="pam-000000000000000", id="foreign", labels={}, workspace="default")]
    if guest.exists():
        item = json.loads(guest.read_text())
        if Path("replace").exists():
            item["id"] = "different"
        guests.append(item)
        if delay.exists():
            delay.unlink()
            guest.unlink()
    reply = dict(sandboxes=guests, next_page_token="")
elif op == "sandbox delete":
    assert args == ["sandbox", "delete", json.loads(guest.read_text())["name"]]
    delay.touch()
    reply = {}
else:
    raise AssertionError(op)
print(json.dumps(reply))
"""


class CancellationProbeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.cli = self.root / "os10/bin/openshell"
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text(f"#!{sys.executable} -S\n" + _CLI)
        self.cli.chmod(0o700)

    def invoke(self, *flags):
        return subprocess.run(
            [sys.executable, "-B", "-S", "-m", "pach_harness.cancel_probe",
             "--runtime", str(self.root), *flags], cwd=_HARNESS, env={},
            capture_output=True, text=True, timeout=45)

    def test_scoped_child_cancellation_reconciliation_and_replay(self):
        process = self.invoke("--synthetic-only")
        self.assertEqual(process.returncode, 0, process.stderr)
        report = json.loads(process.stdout)
        self.assertEqual(report["gateway"], "pam-vm")
        self.assertEqual(report["driver"], "vm")
        self.assertEqual(report["phase_at_cancel"], "executing")
        self.assertEqual(report["phase"], "cancelled")
        self.assertTrue(report["cancel_requested"])
        self.assertEqual(report["sandbox_id"], "owned-id")
        self.assertEqual(report["outcome"], "unknown")
        self.assertTrue(report["orphan_observed"])
        self.assertEqual(report["cleanup"], "confirmed")
        self.assertFalse(report["active_after"])
        self.assertTrue(report["replay_blocked"])
        self.assertNotIn("foreign", process.stdout)
        self.assertNotIn(str(self.root), process.stdout)
        self.assertNotIn("nonce", report)
        self.assertFalse((self.home / "allocated").exists())
        calls = (self.home / "calls").read_text().splitlines()
        self.assertEqual(calls.count("sandbox create"), 1)
        self.assertEqual(calls.count("sandbox exec"), 1)
        self.assertEqual(calls.count("sandbox delete"), 1)
        self.assertGreaterEqual(calls[calls.index("sandbox delete"):].count("sandbox list"), 3)
        self.assertEqual(json.loads((self.home / "step").read_text()),
                         dict(source=drill._TASK, payload=None))
        shell = drill._Pilot(**drill._options(self.root, report["attempt_id"]))
        self.assertEqual(shell.status()["phase"], "cancelled")
        self.assertEqual(shell.status()["cleanup"], "confirmed")

    def test_no_delete_on_replaced_identity(self):
        (self.home / "replace").touch()
        outcome = self.invoke("--synthetic-only")
        self.assertEqual(outcome.returncode, 1)
        self.assertFalse(outcome.stdout)
        self.assertNotIn("sandbox delete", (self.home / "calls").read_text())
        self.assertTrue((self.home / "allocated").exists())

    def test_no_unapproved_command_or_abbreviation(self):
        for flags in ((), ("--synthetic",), ("--synthetic-only", "--name", "foreign")):
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke(*flags).returncode, 2)
        self.assertFalse((self.home / "calls").exists())

    def test_private_directories_and_reviewed_cli_path(self):
        self.home.chmod(0o755)
        with self.assertRaises(LiveShellError):
            drill.run(self.root)
        self.home.chmod(0o700)
        self.cli.unlink()
        self.cli.symlink_to(sys.executable)
        with self.assertRaises(LiveShellError):
            drill.run(self.root)
        self.assertFalse((self.home / "calls").exists())

    def test_unexpected_loopback_registration_stops_before_contact(self):
        self.cli.write_text(self.cli.read_text().replace("127.0.0.1:17671", "127.0.0.1:17672"))
        report = self.invoke("--synthetic-only")
        self.assertEqual(report.returncode, 1)
        self.assertFalse(report.stdout)
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["--version", "gateway list"])

    def test_endpoint_and_replay_fail_closed(self):
        options = drill._options(self.root, "d"*32)
        with patch.object(drill.LiveOpenShell, "probe",
                          return_value=dict(drill._TARGET, endpoint="https://localhost:17672")):
            with self.assertRaisesRegex(LiveShellError, "unexpected microVM"):
                drill.run(self.root)
        # An absent launch fence is a failed challenge and cannot reach the CLI.
        with self.assertRaisesRegex(LiveShellError, "crossed"):
            drill._check_replay(options)
        self.assertFalse((self.home / "calls").exists())
