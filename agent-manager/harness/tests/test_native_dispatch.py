"""Check the admin-to-robot handoff without an external service."""
from contextlib import contextmanager
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from pach_harness import native_dispatch as dispatch


class DispatchCredentialsTests(unittest.TestCase):
    def test_project_scope_checked_before_access(self):
        with patch.object(dispatch.pilot, "_admin") as admin:
            for project in ("default", "pam-live-03", "pam-d-abc"):
                with self.assertRaises(dispatch.Blocked), dispatch.session(None, project, provision=True):
                    self.fail()
            admin.assert_not_called()

    def test_failed_provision_drops_both_grants_and_revokes(self):
        calls = []
        project = "pam-d-0123456789"
        principal = "robot:pam-test"

        @contextmanager
        def robot(cli, admin):
            try:
                yield principal, "a" * 32
            finally:
                calls.append("revoke")

        def read(cli, *args, token):
            calls.append(args)
            if args[:2] == ("list", "pipeline"):
                return ""
            if args[0] == "list":
                return json.dumps({"repo": dict(type="user", name="tasks", project={"name": project})})
            if args[:2] == ("auth", "get"):
                return principal + ": [repoOwner]"

        with patch.object(dispatch.pilot, "_admin", return_value=(None, "a" * 32, "operator")), \
                patch.object(dispatch.pilot, "robot", robot), patch.object(dispatch, "_read", read):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                with dispatch.session(Path("."), project, provision=True) as credentials:
                    self.assertEqual(credentials.principal, principal)
                    self.assertNotEqual(credentials.session_token, "operator")
                    raise RuntimeError("simulated")
        self.assertEqual(calls[-3][2:6], ("repo", "tasks", "none", principal))
        self.assertEqual(calls[-2][2:], ("project", project, "none", principal))
        self.assertEqual(calls[-1], "revoke")

    def test_lost_create_reply_stops_with_fresh_operator_before_writer_cleanup(self):
        project = "pam-tree-123456abcd"
        pipeline = dict(pipeline=dict(project={"name": project}, name="review-notes"), version="1")
        calls = []

        @contextmanager
        def robot(*args):
            try:
                yield "robot:pam-test", "e" * 32
            finally:
                calls.append("revoke")

        def read(cli, *args, token):
            calls.append(args)
            if args[:2] == ("list", "pipeline"):
                self.assertEqual(token, "fresh")
                return json.dumps(pipeline)
            if args[:2] == ("stop", "pipeline"):
                self.assertEqual(token, "fresh")
                pipeline.update(state="PIPELINE_PAUSED", stopped=True)
            return ""

        with patch.object(dispatch.pilot, "_admin", side_effect=[
                (None, "a" * 32, "provision"), (None, "a" * 32, "fresh")]), \
                patch.object(dispatch.pilot, "robot", robot), patch.object(dispatch, "_read", read):
            with self.assertRaises(TimeoutError):
                with dispatch.session(Path("."), project, provision=True, reports=True):
                    raise TimeoutError("lost creation reply and expired writer")
        self.assertEqual([c for c in calls if c[:2] == ("stop", "pipeline")], [
            ("stop", "pipeline", "review-notes", "--project", project)])
        self.assertEqual(calls[-1], "revoke")
        self.assertEqual(sum(c[:2] == ("list", "pipeline") for c in calls), 2)

    def test_unexpected_pipeline_is_never_stopped(self):
        with patch.object(dispatch.pilot, "_admin", return_value=(None, None, None)), \
                patch.object(dispatch, "_read", return_value='{"version":"2"}') as command:
            with self.assertRaisesRegex(dispatch.Blocked, "unexpected_pipeline"):
                dispatch._stop_created_pipeline(None, "pam-d-abcde12345")
            self.assertEqual(command.call_count, 1)

    def test_no_anonymous_dispatch_or_resume(self):
        from tempfile import TemporaryDirectory
        from pach_harness import recovery_demo
        with TemporaryDirectory() as root:
            for options in ({}, dict(restore="pam-d-123456abcd", resume=True)):
                with self.assertRaisesRegex(recovery_demo.PachError, "--native"):
                    recovery_demo.run(Path(root), **options)
            self.assertEqual(list(Path(root).iterdir()), [])
