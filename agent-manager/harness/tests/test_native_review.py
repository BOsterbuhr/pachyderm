"""The host derives reviewer scope from Pachyderm, never a supplied username."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import native_review as review
from pach_harness.native_identity import IdentityDenied


class NativeReviewTests(unittest.TestCase):
    def setUp(self):
        self.policy = Path(self.enterContext(tempfile.TemporaryDirectory())) / "policy"
        self.user = "user:viewer@pam.local"
        self.scope = dict(tenant="private", project="pam-a", role="observer")
        self.mapping = dict(schema=1, principals=[dict(principal=self.user, subject=self.user,
                                                     **self.scope)], revoked=[])
        self.policy.write_text(json.dumps(self.mapping))
        self.authenticate = review.NativeReviewer("cli", {}, self.policy)
        self.enterContext(patch.object(review.local_login, "_cluster"))
        self.identity = self.enterContext(patch.object(review, "_read"))
        self.grants = self.enterContext(patch.object(review, "_grants"))
        self.identity.return_value = f'You are "{self.user}"\nsession expires: 01 Jan 60 00:00 UTC\n'

    def test_verify_each_time(self):
        token = "a" * 32
        actor = self.authenticate(token, **self.scope)
        self.assertEqual(actor.principal, self.user)
        self.grants.assert_called_once_with("cli", token, "pam-a", own=True)
        self.mapping["revoked"] = [self.user]
        self.policy.write_text(json.dumps(self.mapping))
        with self.assertRaises(IdentityDenied):
            self.authenticate(token, **self.scope)
        self.assertEqual(self.identity.call_count, 2)

    def test_expired_forged_or_out_of_scope_sessions(self):
        token = "a" * 32
        for field in self.scope:
            with self.assertRaises(review.pach_auth.Blocked):
                self.authenticate(token, **dict(self.scope, **{field: "other"}))
        self.identity.return_value = f'You are "{self.user}"\nsession expires: 01 Jan 20 00:00 UTC\n'
        with self.assertRaises(review.pach_auth.Blocked):
            self.authenticate(token, **self.scope)
        with self.assertRaises(review.pach_auth.Blocked):
            self.authenticate(self.user, **self.scope)
        self.grants.assert_not_called()

    def test_audit_requires_a_decision_from_this_read(self):
        with review.closing(review.Store(self.policy.parent / "runs.sqlite")) as store:
            run = review.create_review_tree(store, review.GOAL, "own", tenant="private", project="pam-a")
        token = "b" * 32

        def probe(expected):
            review._denied(self.policy.parent / "runs.sqlite", self.policy, self.authenticate,
                           run.run_id, token, expected)

        self.mapping["revoked"] = [self.user]
        self.policy.write_text(json.dumps(self.mapping))
        probe("revoked")
        with self.assertRaisesRegex(review.pach_auth.Blocked, "review_denial_unconfirmed"):
            probe("foreign")
        self.identity.side_effect = TimeoutError()
        with self.assertRaisesRegex(review.pach_auth.Blocked, "review_denial_unconfirmed"):
            probe("revoked")
        self.identity.side_effect = None
        self.policy.unlink()
        with self.assertRaisesRegex(review.pach_auth.Blocked, "review_denial_unconfirmed"):
            probe("revoked")

    def test_s3_preflight_precedes_session(self):
        with patch.object(review.native_access, "_s3", return_value="unavailable") as s3:
            with self.assertRaisesRegex(review.pach_auth.Blocked, "anonymous_s3_unconfirmed"):
                review._check_receipt("cli", "private", self.user, {}, False)
            s3.assert_called_once_with(None, self.user, {})

    def test_inherited_permissions_do_not_match_observer(self):
        self.identity.return_value = json.dumps(dict(project=dict(name="pam-a"),
            auth_info=dict(roles=["projectOwner"], permissions=["PROJECT_LIST_REPO"])))
        with self.assertRaises(review.pach_auth.Blocked):
            review.pach_auth._permissions(json.loads(self.identity.return_value),
                                          "projectViewer", {"PROJECT_LIST_REPO"})
