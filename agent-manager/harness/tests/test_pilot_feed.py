"""Exercise the published synthetic pilot without a live service or credentials."""

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from pach_harness.native_identity import Principal
from pach_harness.pilot import PilotTree
from pach_harness.review_feed import ReviewFeed
from pach_harness.store import Store


class PilotFeedTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = root / "tree.sqlite"
        self.policy = root / "policy.json"
        self.store = self.enterContext(closing(Store(self.db)))
        example = Path(__file__).resolve().parents[2] / "evidence" / "native-tree.json"
        self.state = json.loads(example.read_bytes())
        self.project = self.state["project"]
        self.run = self.state.pop("run_id")
        self.events = self.state.pop("events")
        self.reader = Principal("reader-1", "synthetic", self.project, "observer", "robot:reader")
        self.verify = Mock(return_value=self.reader)
        self.grant(self.reader)
        # Use the real admission profile and restore only the public test data.
        tree = PilotTree.start(self.store, None, None, Mock(project=self.project))
        with self.store._db as db:
            db.execute("UPDATE runs SET run_id=?, version=?, state=? WHERE run_id=?",
                       (self.run, len(self.events), json.dumps(self.state), tree.run_id))
            for event in self.events:
                seq, at = event.pop("seq"), event.pop("at")
                db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (self.run, seq, at, json.dumps(event)))
        self.feed = ReviewFeed(self.db, self.policy, self.verify, pilot_project=self.project)

    def grant(self, actor, revoked=()):
        self.policy.write_text(json.dumps(dict(schema=1, principals=[asdict(actor)], revoked=revoked)))

    def deny(self, feed):
        with self.assertRaisesRegex(PermissionError, "^review_denied$"):
            feed.read(self.run, "synthetic-session")

    def test_paged_native_receipts_and_full_redacted_console(self):
        version = len(self.events)
        view = self.feed.read(self.run, "synthetic-session", after=version-2)
        self.verify.assert_called_once_with("synthetic-session", tenant="synthetic",
                                            project=self.project, role="observer")
        self.assertEqual(view["version"], version)
        self.assertEqual(len(view["agents"]), 6)
        self.assertEqual(len(view["jobs"]), 3)
        self.assertEqual(len(view["artifacts"]), 6)
        for table in ("events", "sandbox_receipts"):
            self.assertEqual([e["seq"] for e in view[table]], [version-1, version])
        for receipt in view["sandbox_receipts"]:
            self.assertEqual(receipt.keys(), {"seq", "agent_id", "sandbox_id", "deleted"})
        self.assertTrue(all("content" not in f for f in view["artifacts"]))
        self.assertTrue(all("image" not in j for j in view["jobs"]))
        page = self.feed.console(self.run, "synthetic-session", expected_version=version)
        self.assertIn("Live pilot", page)
        self.assertIn(self.project, page)
        self.assertIn(view["jobs"][0]["spec_commit"], page)
        self.assertIn(self.state["sandbox_receipts"][0]["sandbox_id"], page)
        self.assertNotIn(self.state["jobs"][0]["image"], page)
        self.assertNotIn('"content":', page)
        self.grant(self.reader, revoked=[self.reader.subject])
        with self.assertRaises(PermissionError):
            self.feed.console(self.run, "synthetic-session")

    def test_requires_an_explicit_valid_pin(self):
        self.deny(ReviewFeed(self.db, self.policy, self.verify))
        for bad in ("", False, "pam-live-01", "pam-tree-012345678", "pam-tree-01234567890",
                    "pam-tree-ABCDEF0123", "pam-tree-012345678g", self.project + "\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ReviewFeed(self.db, self.policy, self.verify, pilot_project=bad)
        with self.assertRaises(TypeError):
            ReviewFeed(self.db, self.policy, self.verify, self.project)

    def test_denies_wrong_tenant_project_and_role_even_with_policy_mapping(self):
        for change in (dict(tenant="other"), dict(project="pam-other"), dict(role="manager")):
            actor = replace(self.reader, **change)
            self.grant(actor)
            self.verify.return_value = actor
            self.deny(self.feed)

    def test_no_fallback_for_malformed_foreign_or_scoped_profiles(self):
        scope = dict(tenant="synthetic", project=self.project)
        for profile in (None, "fixture", {}, {"pilot": "pam-tree-0000000000"},
                        {"pilot": self.project, "review_scope": scope}, {"review_scope": scope}):
            with self.store._db as db:
                db.execute("UPDATE runs SET spec=?", (json.dumps(dict(profile=profile)),))
            self.deny(self.feed)
        self.verify.assert_not_called()

    def test_live_mode_and_matching_project_required_in_checkpoint(self):
        for updates in (dict(mode="simulation"), dict(mode="pachyderm-pilot"),
                        dict(project="pam-other"), dict(tenant="other"), dict(project=None)):
            state = dict(self.state, **updates)
            if updates == dict(project=None):
                state.pop("project")
            with self.store._db as db:
                db.execute("UPDATE runs SET state=?", (json.dumps(state),))
            self.deny(self.feed)
