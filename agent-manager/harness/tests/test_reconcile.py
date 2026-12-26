"""A missing acknowledgement must never cause a second task to be published."""
from functools import partial
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.live_pach import LivePach, PachError
from pach_harness.reconcile import Observer, save_binding
if __package__:
    from .test_live_pach import Cluster, ENDPOINT, IMAGE, PROJECT
else:
    from test_live_pach import Cluster, ENDPOINT, IMAGE, PROJECT


class ReadbackTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.cluster = Cluster()
        self.host = LivePach(ENDPOINT, project=PROJECT, image=IMAGE)
        self.host._cmd = self.cluster
        self.host.provision()
        self.read = Observer(ENDPOINT, project=PROJECT, image=IMAGE)
        self.host.before_upload = partial(save_binding, self.directory, "case", 1, "a2")

    def run_check(self, *, finished=True):
        def query(*args, **kwargs):
            if args[:2] == ("inspect", "commit") and finished:
                return self.cluster("wait", "commit", args[2], "--raw")
            return self.cluster(*args, **kwargs)
        with patch.object(LivePach, "_cmd", side_effect=query):
            return self.read.reconcile(self.directory)

    def test_lost_wait_recovered_read_only(self):
        src = self.host.put_evidence("a2", b"staging report")
        self.host.before_upload = partial(save_binding, self.directory, "case", 2, "a2")
        commit = self.host.publish({"schema": 1, "words": 2, "lines": 1,
                                    "source_commit": src["commit"], "repo": src["repo"],
                                    "actor": "a2", "run_id": "case", "turn": 2,
                                    "sha256": src["sha256"]})
        with patch.object(self.host, "_cmd", side_effect=PachError("lost wait")):
            with self.assertRaises(PachError):
                self.host.wait(commit)
        self.cluster.commands.clear()
        check = self.run_check()
        self.assertEqual(check["verified_jobs"], [commit])
        self.assertEqual(check["verified_reports"], [src["commit"]])
        self.assertFalse(set(self.cluster.commands) & {("start", "commit"), ("finish", "commit"),
                                                      ("put", "file"), ("create", "repo")})
        with self.assertRaises(PachError):
            self.read._cmd("create", "project", "pam-test")

    def test_duplicate_binding_and_incorrect_counts(self):
        src = self.host.put_evidence("a2", b"staging report")
        source = json.loads((self.directory / "binding-001.json").read_text())
        duplicate = self.directory / "binding-099.json"
        duplicate.write_text(json.dumps(dict(source, turn=99)))
        with self.assertRaisesRegex(PachError, "Duplicate"):
            self.run_check()
        duplicate.unlink()
        self.host.before_upload = partial(save_binding, self.directory, "case", 2, "a2")
        self.host.publish(dict(schema=1, actor="a2", run_id="case", turn=2, repo=src["repo"],
                               words=50, lines=1, sha256=src["sha256"], source_commit=src["commit"]))
        with self.assertRaisesRegex(PachError, "packet content"):
            self.run_check()

    def test_failed_checkpoint_blocks_upload(self):
        self.host.before_upload = lambda *args: self.fail_write()
        with self.assertRaises(OSError):
            self.host.put_evidence("a2", b"hold")
        self.assertNotIn(("put", "file"), self.cluster.commands)
        self.assertNotIn(("finish", "commit"), self.cluster.commands)
        with self.assertRaises(PachError):
            self.host.put_evidence("a2", b"retry blocked")

    @staticmethod
    def fail_write():
        raise OSError("disk full")

    def test_fail_closed_on_incomplete_or_modified_bindings(self):
        self.host.put_evidence("a2", b"one synthetic report")
        with self.assertRaises(PachError):
            self.run_check(finished=False)
        path = self.directory / "binding-001.json"
        orig = json.loads(path.read_bytes())
        for key, bad in (("sha256", "f" * 64), ("actor", "a4"), ("project", "pam-other"),
                         ("repo", "private"), ("turn", 3), ("spec", "a" * 32)):
            with self.subTest(key=key), self.assertRaises(PachError):
                path.write_text(json.dumps({**orig, key: bad}))
                self.run_check()
