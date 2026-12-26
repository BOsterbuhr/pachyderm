"""Synthetic, local observer tests. No external issuer or service is contacted."""

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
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
