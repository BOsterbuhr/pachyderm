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
