"""Synthetic pachctl responses, including contexts that carry private CLI fields."""
import json
import os
import unittest
from unittest.mock import call, patch

from pach_harness import pachctl_context as context
from pach_harness.pachctl_runner import CommandError


BINARY = "/unused/pachctl"
TARGET = {"project": "demo", "deployment_id": "cluster-1"}
PROFILE = {"project": "demo", "cluster_deployment_id": "cluster-1",
           "session_token": "private-token", "server_cas": "private-ca",
           "active_transaction": "private-transaction", "pachd_address": "grpc://private-host:80"}


def encode(obj):
    return (json.dumps(obj) + "\n").encode()


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(context, "run"))

    def test_uses_cli_selected_context_and_returns_only_public_fields(self):
        self.run.side_effect = [b"local-test\n", encode(PROFILE), encode(dict(TARGET, details="private"))]
        self.assertEqual(context.verify(BINARY, dict(TARGET, extra="private")), dict(TARGET, context="local-test"))
        self.assertEqual(self.run.call_args_list, [
            call(BINARY, ["config", "get", "active-context"], b"", timeout=5),
            call(BINARY, ["config", "get", "context", "--", "local-test"], b"", timeout=5),
            call(BINARY, ["inspect", "cluster", "--raw"], b"", timeout=15),
        ])

    def test_default_project_and_missing_local_deployment_require_live_verification(self):
        for profile in ({}, {"project": "", "cluster_deployment_id": ""}):
            self.run.side_effect = [b"test\n", encode(profile)]
            self.assertEqual(context.active(BINARY), dict(context="test", project="default"))
            self.run.side_effect = [b"test\n", encode(profile), encode(TARGET)]
            target = dict(TARGET, project="default")
            self.assertEqual(context.verify(BINARY, target), dict(target, context="test"))

    def test_describe_preserves_context_aliases_and_argv_boundary(self):
        for name in ("grpc://localhost:80", "localhost:80", "project demo", "--help"):
            self.run.reset_mock()
            self.run.return_value = encode(PROFILE)
            result = context.describe(BINARY, name)
            self.assertEqual(result, dict(TARGET, context=name))
            self.run.assert_called_once_with(BINARY, ["config", "get", "context", "--", name], b"", timeout=5)

    def test_describe_rejects_invalid_names_before_invoking_cli(self):
        for name in (None, [], "", " ", "bad\ncontext", "bad\x00context", "x" * 513):
            with self.assertRaises(CommandError):
                context.describe(BINARY, name)
        self.run.assert_not_called()

    def test_refuses_invalid_or_ambiguous_cli_responses_without_echoing_data(self):
        for replies in ([b""], [b"NONE\n"], [b"private\nsecond\n"], [b"private\x00"], [b"\xff"],
                        [CommandError("private")], [b"test", CommandError("private")],
                        [b"test", b'{"project":"private","project":"demo"}'],
                        [b"test", b'{"project": "private"],broken'], [b"test", b"[]"],
                        [b"test", encode({"cluster_deployment_id": False})],
                        [b"test", encode({"project": None})], [b"test", encode({"project": "private/path"})]):
            with self.subTest(replies=replies):
                self.run.side_effect = replies
                with self.assertRaises(CommandError) as raised:
                    context.active(BINARY)
                self.assertNotIn("private", str(raised.exception))

    def test_missing_manager_identity_never_runs_cli(self):
        for target in (None, {}, {"project": "demo"}, {"deployment_id": "cluster-1"},
                       dict(TARGET, project=""), dict(TARGET, deployment_id=False)):
            with self.assertRaises(CommandError):
                context.verify(BINARY, target)
        self.run.assert_not_called()

    def test_local_mismatch_stops_before_contacting_any_cluster(self):
        for profile in (dict(PROFILE, project="other"), dict(PROFILE, cluster_deployment_id="other")):
            self.run.reset_mock()
            self.run.side_effect = [b"test", encode(profile)]
            with self.assertRaisesRegex(CommandError, "does not match"):
                context.verify(BINARY, TARGET)
            self.assertEqual(self.run.call_count, 2)

    def test_live_identity_required_even_when_local_cache_matches(self):
        def fake_cli(*args, **kwargs):
            self.assertEqual(os.environ.get("PACHD_ADDRESS"), "grpc://override:80")
            return next(replies)

        self.run.side_effect = fake_cli
        with patch.dict(os.environ, PACHD_ADDRESS="grpc://override:80"):
            for live in (b"{}", b"private", b"null", encode({"deployment_id": "private-other"})):
                replies = iter([b"test", encode(PROFILE), live])
                with self.assertRaises(CommandError) as raised:
                    context.verify(BINARY, TARGET)
                self.assertNotIn("private", str(raised.exception))
        self.run.side_effect = [b"test", encode(PROFILE), CommandError("private")]
        with self.assertRaisesRegex(CommandError, "Unable to inspect") as raised:
            context.verify(BINARY, TARGET)
        self.assertNotIn("private", str(raised.exception))
