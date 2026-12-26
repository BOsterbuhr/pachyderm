import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from unittest.mock import patch

from pach_harness.operate import operate
from pach_harness.store import Store
from pach_harness.tree_fixture import GOAL, TreeFixture
from pach_harness.tree_provider import TreeModel


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cmd = [sys.executable, "-B", "-m", "pach_harness",
                    "--db", str(Path(tmp.name) / "demo.sqlite")]

    def invoke(self, *args, expected=0):
        r = subprocess.run([*self.cmd, *args], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, expected, r.stderr)
        return json.loads(r.stdout) if r.stdout else None

    def test_demo_and_replay(self):
        result = self.invoke("demo", "--key", "demo")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["steps"], 7)
        self.assertEqual(result["external_writes"], 0)
        self.assertEqual(result, self.invoke("replay", result["run_id"]))
        self.assertEqual(result, self.invoke("demo", "--key", "demo"))

    def test_manual_review_across_processes(self):
        result = self.invoke("start", "--key", "manual")
        rid = result["run_id"]
        digest = result["review"]["digest"]
        self.invoke("demo", "--key", "manual", expected=2)
        self.assertEqual(self.invoke("suspend", rid)["status"], "suspended")
        self.invoke("resume", rid, "--approve", digest, expected=2)
        fresh = self.invoke("resume", rid)
        digest2 = fresh["review"]["digest"]
        self.assertNotEqual(digest, digest2)
        self.assertEqual(self.invoke("resume", rid, "--approve", digest2)["status"], "complete")
        self.invoke("resume", rid, "--approve", digest2, expected=2)

    def test_deny_persists(self):
        p = self.invoke("start")
        rid = p["run_id"]
        self.invoke("resume", rid, "--deny", p["review"]["digest"])
        self.assertEqual(self.invoke("inspect", rid)["status"], "denied")

    def test_tree_restart_and_offline_snapshot(self):
        def response(body):
            context = json.loads(json.loads(body)["messages"][1]["content"])
            msg = {"content": json.dumps(TreeFixture().next_call(context))}
            return json.dumps({"choices": [{"message": msg}]}).encode()
        path = Path(self.cmd[-1])
        store = Store(path)
        self.addCleanup(store.close)
        args = Namespace(endpoint="https://example.invalid/respond", model="provider",
                         goal=GOAL, key="repeat", inspect=None, console=None,
                         snapshot=path.with_suffix(".json"))
        with patch.object(TreeModel, "_post", side_effect=response) as calls:
            first = operate(store, args)
            snapshot = json.loads(args.snapshot.read_text())
            args.snapshot = None
            self.assertEqual(first, operate(store, args))
            self.assertEqual(calls.call_count, 22)
        copy = path.with_suffix(".copy.json")
        self.assertEqual(first, self.invoke("tree", "--inspect", first["run_id"],
                                             "--snapshot", str(copy)))
        self.assertEqual(snapshot, json.loads(copy.read_text()))
        self.assertEqual(first["external_writes"], 0)
        self.assertEqual(snapshot["jobs"][0]["input_commit"], snapshot["artifacts"][0]["id"])
