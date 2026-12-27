"""Exercise the fixed agent guest and real broker with a simulated VM gateway."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from pach_harness import live_shell, mcp_agents as agents

if __package__:
    from .test_live_shell import Gateway
else:
    from test_live_shell import Gateway


class GuestCase(unittest.TestCase):
    source = agents._SOURCE

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "home").mkdir(mode=0o700)
        (self.root / "os10/bin").mkdir(parents=True)
        (self.root / "os10/bin/openshell").symlink_to(sys.executable)
        gateway = self.gateway = Gateway()
        gateway.profile.update(name="pam-vm", endpoint="https://127.0.0.1:17671")
        driver = dict(name="vm", capabilities=dict(driver_name="openshell-driver-vm", driver_version="0.1.10"))
        gateway.info.update(gateway="pam-vm", server=gateway.profile["endpoint"], compute_drivers=[driver])
        self.enterContext(patch.object(live_shell.LiveOpenShell, "_call", side_effect=self.dispatch))
        self.enterContext(patch.object(live_shell.time, "sleep"))

    def dispatch(self, *args, **kwargs):
        if args[:2] == ("sandbox", "create"):
            self.gateway.deleting = False
        if args[:2] == ("sandbox", "exec"):
            # Match the identity in the simulated VM. Only the packaged source
            # reaches the isolated interpreter, with the broker's actual bootstrap.
            self.assertEqual(json.loads(kwargs["data"])["source"], self.source)
            identity = "import os\nos.getuid = os.getgid = lambda: 1500\nos.path.lexists = lambda path: False\n"
            self.gateway.exec_result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", "-c", identity + args[-1]],
                input=kwargs["data"], timeout=5, capture_output=True, env={}, check=True).stdout
        return self.gateway(*args, **kwargs)


class AgentsTests(GuestCase):
    def call(self, agent, message, inputs=None):
        attempt = uuid4().hex
        output = agents.invoke(self.root, attempt, agent, message, inputs or {})
        receipt = output["sandbox"]
        self.assertEqual(receipt["attempt_id"], attempt)
        self.assertEqual(receipt["driver"], "vm")
        self.assertTrue(receipt["deleted"])
        self.assertNotIn("endpoint", receipt)
        self.assertIsNone(self.gateway.item)
        return output["text"]

    def test_branch_and_merge(self):
        message = "[2,4,4,6,null]"
        results = {name: self.call(name, message) for name in ("profile", "statistics", "quality")}
        self.assertEqual(json.loads(results["profile"])["types"], {"number": 4, "null": 1})
        self.assertEqual(json.loads(results["statistics"])["mean"], 4)
        checks = json.loads(results["quality"])
        self.assertEqual((checks["duplicates"], checks["missing"]), (1, 1))
        report = self.call("report", "unused", results)
        self.assertNotIn("unused", self.gateway.request["payload"]["params"]["arguments"]["message"])
        for name, text in results.items():
            self.assertIn("## " + name, report)
            self.assertIn(text, report)
        self.assertEqual(self.gateway.operations().count("sandbox create"), 4)
        self.assertEqual(self.gateway.operations().count("sandbox delete"), 4)

    def test_record_preserves_untrusted_text_as_data_and_attempt_is_single_use(self):
        message = "  π\nraise SystemExit(7)\n" + "🍎" * 3960 + " \n"
        self.assertEqual(self.call("record", message), message)
        request = self.gateway.request["payload"]
        self.assertEqual(request["method"], "tools/call")
        self.assertNotIn(message, self.gateway.request["source"])
        with self.assertRaises(agents.AgentError):
            agents.invoke(self.root, request["id"], "record", message, {})
        self.assertEqual(self.gateway.operations().count("sandbox create"), 1)

    def test_records_text_and_nonfinite_values(self):
        data = '[{"v":1,"k":true},{"v":null},{"v":9,"k":false}]'
        self.assertEqual(json.loads(self.call("quality", data))["missing_fields"], 2)
        values = json.loads(self.call("statistics", data))["numeric_fields"]
        self.assertEqual(set(values), {"v"})
        self.assertEqual(values["v"]["median"], 5)
        rows = json.loads(self.call("statistics", "ignored", {"left": "cost 1.25\n 3.75", "right": "[2,4]"}))
        self.assertEqual((rows["left"]["mean"], rows["right"]["mean"]), (2.5, 3))
        self.assertTrue(json.loads(self.call("quality", "[1e999]"))["invalid_json"])
        with self.assertRaises(agents.AgentError):
            self.call("statistics", "[1e999]")
        self.assertIsNone(self.gateway.item)

    def test_report_bounds_each_parent_and_preserves_unicode(self):
        report = self.call("report", "ignored", {"first": "🍎" * 3000, "last": "small result"})
        self.assertLessEqual(len(report.encode()), 3072)
        self.assertIn("🍎…", report)
        self.assertIn("## last", report)
        self.assertIn("small result", report)

    def test_limits_before_creating_guest(self):
        for method, message, parents in [
                ("shell", "demo", {}), ("record", "   ", {}), ("record", "x" * 4001, {}),
                ("profile", "demo", {"../other": "x"}), ("quality", "demo", {"a": "\ud800"}),
                ("report", "demo", {k: "a" for k in "abcde"}),
                ("report", "demo", {k: "🍎" * 4000 for k in "ab"})]:
            with self.assertRaises(agents.AgentError):
                self.call(method, message, parents)
        self.assertFalse(self.gateway.calls)

    def test_receipt_and_reply_must_match_attempt(self):
        original = live_shell.LiveOpenShell.run

        def corrupt(shell, **kw):
            receipt = original(shell, **kw)
            mutate(receipt)
            return receipt

        with patch.object(live_shell.LiveOpenShell, "run", corrupt):
            for mutate in (lambda r: r.update(deleted=False),
                           lambda r: r.update(step_sha256="0" * 64),
                           lambda r: r["result"].update(id="other"),
                           lambda r: r["result"]["result"]["content"][0].update(text="modified")):
                with self.assertRaises(agents.AgentError):
                    self.call("record", "original")
                self.assertIsNone(self.gateway.item)

    def test_ambiguous_launch_keeps_recovery_journal_and_never_retries(self):
        self.gateway.lose_create = True
        attempt = "a" * 32
        for _ in range(2):
            with self.assertRaises(agents.AgentError) as failure:
                agents.invoke(self.root, attempt, "quality", "demo", {})
            self.assertNotIn("pam-", str(failure.exception))
        state = (self.root / "home" / ("pam-" + attempt + ".attempt")).read_text().splitlines()[-1]
        self.assertEqual(json.loads(state)["state"]["cleanup"], "approval_required")
        self.assertEqual(self.gateway.operations().count("sandbox create"), 1)
        self.assertNotIn("sandbox exec", self.gateway.operations())
        self.assertNotIn("sandbox delete", self.gateway.operations())
