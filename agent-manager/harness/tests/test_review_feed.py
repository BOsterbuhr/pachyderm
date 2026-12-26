"""Synthetic, local observer tests. No external issuer or service is contacted."""

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from pach_harness.native_identity import Principal
from pach_harness.review_feed import ReviewFeed, create_review_tree
from pach_harness.store import Store
from pach_harness.tree import AgentTree
from pach_harness.tree_fixture import GOAL, TreeFixture


READER = Principal("person-1", "team-a", "pam-demo", "observer", "user:reader@example.invalid")
SCOPE = dict(tenant=READER.tenant, project=READER.project)


def call(tool, **args):
    return dict(tool=tool, args=args, reason="Synthetic public purpose")


class FeedTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = root / "checkpoints.sqlite"
        self.policy = root / "policy.json"
        self.publish()
        self.store = self.enterContext(closing(Store(self.db)))
        self.tree = create_review_tree(self.store, GOAL, "case", profile="private-profile", **SCOPE)
        self.run = self.tree.run_id
        self.session = object()
        self.verify = Mock(return_value=READER)
        self.feed = ReviewFeed(self.db, self.policy, self.verify)

    def publish(self, actor=READER, revoked=()):
        policy = dict(schema=1, principals=[asdict(actor)], revoked=revoked)
        new = self.policy.with_suffix(".new")
        new.write_text(json.dumps(policy))
        new.replace(self.policy)

    def denied(self, run):
        with self.assertRaisesRegex(PermissionError, "^review_denied$"):
            self.feed.read(run, self.session)

    def test_read_is_scoped_and_does_not_advance_the_tree(self):
        expected = self.tree.run(TreeFixture())
        before = self.store.load(self.run)
        view = self.feed.read(self.run, self.session)
        self.verify.assert_called_once_with(self.session, role="observer", **SCOPE)
        self.assertEqual(self.store.load(self.run), before)
        self.assertEqual(view["version"], before[0])
        self.assertEqual(view["agents"], expected["agents"])
        self.assertEqual(view["events"], expected["events"])
        self.assertEqual(view["jobs"], expected["jobs"])
        self.assertTrue(view["artifacts"])
        for file in view["artifacts"]:
            self.assertIn("digest", file)
            self.assertNotIn("content", file)
        self.assertNotIn("private-profile", json.dumps(view))
        self.assertFalse({"profile", "history", "waiting", "cursor"} & view.keys())
        self.assertFalse(hasattr(self.feed, "cancel"))

    def test_denies_foreign_and_unbound_runs_and_rebinding(self):
        for change in ({"tenant": "team-b"}, {"project": "pam-peer"}):
            other = dict(SCOPE, **change)
            foreign = create_review_tree(self.store, GOAL, str(change), **other)
            self.denied(foreign.run_id)
            with self.assertRaises(ValueError):
                create_review_tree(self.store, GOAL, "case", profile="private-profile", **other)
        self.denied(AgentTree.create(self.store, GOAL, "unbound").run_id)
        self.denied("unknown")
        with self.assertRaises(TypeError):
            self.feed.read(self.run, self.session, tenant="team-b")

    def test_reload_policy_for_every_read_and_never_reuse_prior_view(self):
        self.feed.read(self.run, self.session)
        self.publish(revoked=[READER.subject])
        self.denied(self.run)
        self.publish(replace(READER, principal="robot:peer"))
        self.denied(self.run)
        self.publish()
        self.feed.read(self.run, self.session)
        self.policy.write_text('{"schema":1,"schema":2}')
        self.denied(self.run)
        self.policy.unlink()
        self.denied(self.run)
        self.assertEqual(self.verify.call_count, 6)

    def test_unverified_or_non_observer_identity_cannot_read(self):
        for role in ("worker", "manager"):
            actor = replace(READER, role=role)
            self.publish(actor)
            self.verify.return_value = actor
            self.denied(self.run)
        self.publish()
        for identity in (None, READER.subject, asdict(READER), replace(READER, subject="fake")):
            self.verify.return_value = identity
            self.denied(self.run)
        self.verify.side_effect = RuntimeError("sensitive adapter detail")
        self.denied(self.run)

    def test_no_body_leak_or_unscoped_nested_records(self):
        self.tree.apply(0, call("pfs_put", path="/private", content="withheld-test-body"))
        view = self.feed.read(self.run, self.session)
        self.assertNotIn("withheld-test-body", json.dumps(view))
        _, state = self.store.load(self.run)
        state["artifacts"][0]["project"] = "other"
        with self.store._db as db:
            db.execute("UPDATE runs SET state=? WHERE run_id=?", (json.dumps(state), self.run))
        self.denied(self.run)

    def test_sensitive_public_text_fails_closed(self):
        self.tree.apply(0, call("complete", result="password=synthetic-example"))
        self.denied(self.run)

    def test_resume_after_restart_includes_current_status_and_new_events_only(self):
        self.tree.apply(0, call("spawn_agent", name="Review", task="Check scope"))
        first = self.feed.read(self.run, self.session, expected_version=1)
        self.assertEqual([e["seq"] for e in first["events"]], [1])
        self.tree.cancel("a2")
        self.tree.apply(2, call("complete", result="Should remain incomplete"))
        resumed = ReviewFeed(self.db, self.policy, self.verify)
        view = resumed.read(self.run, self.session, after=first["version"])
        self.assertEqual(view["version"], 3)
        self.assertEqual([e["seq"] for e in view["events"]], [2, 3])
        self.assertEqual([a["status"] for a in view["agents"]], ["incomplete", "cancelled"])
        self.assertEqual(first["events"] + view["events"], self.tree.snapshot()["events"])
        self.assertEqual(resumed.read(self.run, self.session, after=3)["events"], [])
        self.publish(revoked=[READER.subject])
        with self.assertRaises(PermissionError):
            resumed.read(self.run, self.session, after=3)

    def test_reject_invalid_or_stale_versions_only_after_authorizing(self):
        self.tree.fail(0)
        for args in (dict(after=-1), dict(after=2), dict(after=True), dict(after="0"),
                     dict(expected_version=0), dict(expected_version=True)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "review_version_mismatch"):
                self.feed.read(self.run, self.session, **args)
        with self.assertRaises(ValueError):
            self.feed.console(self.run, self.session, expected_version=0)
        self.publish(revoked=[READER.subject])
        with self.assertRaises(PermissionError):
            self.feed.console(self.run, self.session, expected_version=0)

    def test_interrupted_timeline_cannot_hide_gaps_by_resuming(self):
        self.tree.run(TreeFixture())
        with self.store._db as db:
            db.execute("DELETE FROM events WHERE run_id=? AND seq=1", (self.run,))
        with self.assertRaises(PermissionError):
            self.feed.read(self.run, self.session, after=2)

    def test_console_shows_scope_failure_status_and_only_public_metadata(self):
        self.tree.apply(0, call("pfs_put", path="/report.md", content="withheld-test-body"))
        self.tree.fail(1)
        source = self.feed.console(self.run, self.session, expected_version=2)
        for text in ("<code>team-a</code>", "<code>pam-demo</code>", "<code>2</code>",
                     "File contents are withheld", '"status":"failed"', "/report.md",
                     "default-src 'none'"):
            self.assertIn(text, source)
        self.assertNotIn("withheld-test-body", source)
        self.assertNotIn(READER.principal, source)
        self.publish(revoked=[READER.subject])
        with self.assertRaises(PermissionError):
            self.feed.console(self.run, self.session)


class DemoTests(unittest.TestCase):
    def invoke(self, *args, expected=0):
        command = [sys.executable, "-B", "-S", "-W", "error", "-m", "pach_harness.review_feed",
                   "--demo", *args]
        result = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
        else:
            return json.loads(result.stdout)

    def test_partial_event_response_and_pinned_full_export(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "tree.html"
        view = self.invoke("--after", "1", "--console", str(path))
        self.assertEqual(view["mode"], "simulation")
        self.assertEqual(len(view["agents"]), 6)
        self.assertEqual(view["events"][0]["seq"], 2)
        self.assertEqual(view["events"][-1]["seq"], view["version"])
        self.assertIn("HOLD", view["agents"][0]["result"])
        html = path.read_text()
        self.assertIn(view["run_id"], html)
        self.assertIn('"seq":1,', html)
        self.invoke("--console", str(path), expected=2)
        self.assertEqual(path.read_text(), html)

    def test_no_arbitrary_subject_checkpoint_or_future_cursor(self):
        self.invoke("--subject", "caller", expected=2)
        self.invoke("--db", "other.sqlite", expected=2)
        self.invoke("--after", "999", expected=2)
