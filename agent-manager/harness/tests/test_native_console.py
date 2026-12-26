"""Operator-only Console access and the published, redacted pilot example."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import native_console as console, native_review as review
from pach_harness.console import render
from pach_harness.pach_auth import Blocked


EVIDENCE = Path(__file__).resolve().parents[2] / "evidence"


class NativeConsoleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = "pam-tree-ff0123ff01"

    def test_published_console_reconstructs_without_bodies(self):
        tree = json.loads((EVIDENCE / "native-tree.json").read_bytes())
        expected = render(dict(tree, tenant="synthetic", version=len(tree["events"])), observer=True)
        html = (EVIDENCE / "Native-Review-Console.html").read_text()
        self.assertEqual(html, expected)
        data = json.loads(html.split('<script type="application/json" id="snapshot">')[1].split("</script>")[0])
        self.assertTrue(all("content" not in row for row in data["artifacts"]))
        self.assertEqual(len(data["events"]), 26)
        self.assertEqual(len(data["jobs"]), 3)

    def test_no_untrusted_case_or_session_selection(self):
        for project, name in (("../test", "peer"), (self.project, "admin"), ("pam-live-03", "peer")):
            with self.assertRaises(Blocked):
                console.inspect(self.root, project, name)

    def test_immutable_private_export(self):
        name = console._export(self.root, 6, "first")
        self.assertEqual(console._export(self.root, 6, "first"), name)
        path = self.root / name
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(Blocked):
            console._export(self.root, 6, "second")
        self.assertEqual(path.read_text(), "first")
        path.rename(self.root / "other")
        path.symlink_to(self.root / "other")
        with self.assertRaises(Blocked):
            console._export(self.root, 6, "first")

    def test_file_access_disqualifies_tree_viewer(self):
        ref = dict(name=self.project)
        project = dict(project=ref, auth_info=dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"]))
        repo = dict(repo=dict(project=ref, name="review-notes", type="user"),
                    auth_info=dict(roles=["repoReader"], permissions=list(review.pach_auth._READER)))
        with patch.object(review, "_read", side_effect=[json.dumps(project), json.dumps(repo)]):
            with self.assertRaisesRegex(Blocked, "scope_mismatch"):
                review._grants(None, None, self.project, own=True)

    def test_denied_export_cannot_publish_first_read(self):
        case = self.root / self.project
        native = self.root / "native"
        for directory in (case, native):
            directory.mkdir(mode=0o700)
        (native / (self.project + "-review.json")).touch(mode=0o600)
        db = case / "tree.db"
        db.touch(mode=0o600)
        with console.closing(sqlite3.connect(db)) as conn:
            conn.executescript("CREATE TABLE runs(run_id TEXT); INSERT INTO runs VALUES ('run')")
        self.enterContext(patch.object(console.local_login, "PilotCluster"))
        self.enterContext(patch.object(console.local_login, "_cluster"))
        self.enterContext(patch.object(console.local_login, "_session", return_value="credential"))
        self.enterContext(patch.object(console.native_pilot, "_private", return_value={"deployment_id": "test"}))
        self.enterContext(patch.object(console.pach_auth, "_read"))
        feed = self.enterContext(patch.object(console, "ReviewFeed")).return_value
        feed.read.return_value = dict(version=5, agents=[], events=[], jobs=[], artifacts=[])
        feed.console.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            console.inspect(self.root, self.project, "reviewer", export=True)
        feed.console.assert_called_once_with("run", "credential", expected_version=5)
        self.assertFalse(list(case.glob("*.html")))
