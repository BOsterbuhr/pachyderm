from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import call, patch

from pach_harness import console_role_probe as probe


class NativeProjectTests(unittest.TestCase):
    def setUp(self):
        self.acl = probe._GRANTED
        self.actions = []
        self.effective = []
        self.enterContext(patch.object(probe.auth, "_read", side_effect=self.read))
        self.get = self.enterContext(patch.object(probe, "_snapshot", side_effect=self.deny))

    def read(self, cli, *args, token):
        if args == ("auth", "check", "project", probe._PROJECT):
            self.assertEqual(token, "session")
            if self.effective:
                return self.effective.pop(0)
            if self.acl == probe._GRANTED:
                return "Roles: [projectViewer]\nPermissions: [PROJECT_LIST_REPO]\n"
            return "Roles: []\nPermissions: []\n"
        if args == ("auth", "whoami"):
            self.assertEqual(token, "session")
            return 'You are "' + probe._VIEWER + '"\n'
        self.assertEqual(token, "operator")
        if args == ("auth", "get", "project", probe._PROJECT):
            return "\n".join(self.acl)
        self.assertEqual(args[:4], ("auth", "set", "project", probe._PROJECT))
        self.assertEqual(args[5:], (probe._VIEWER,))
        self.actions.append(args[4])
        self.acl = {"none": probe._OWNER, "projectViewer": probe._GRANTED}[args[4]]
        return ""

    def deny(self, session, *, denied):
        self.assertEqual(session, "session")
        self.assertTrue(denied)
        self.assertEqual(self.acl, probe._OWNER)

    def withdraw(self):
        probe._withdraw("pachctl", "operator", "session")

    def test_same_scope_restored(self):
        self.withdraw()
        self.assertEqual(self.get.call_args_list, [call("session", denied=True)] * 2)
        self.assertEqual(self.actions, ["none", "projectViewer"])
        self.assertEqual(self.acl, probe._GRANTED)

    def test_unexpected_inherited_access_blocks_before_any_change(self):
        self.effective = ["Roles: [projectOwner]\nPermissions: [PROJECT_LIST_REPO]\n"]
        with self.assertRaisesRegex(probe.auth.Blocked, "unexpected_effective_permissions"):
            self.withdraw()
        self.assertFalse(self.actions)
        self.get.assert_not_called()

    def test_http_failure_cannot_substitute_for_effective_withdrawal(self):
        granted = "Roles: [projectViewer]\nPermissions: [PROJECT_LIST_REPO]\n"
        denied = "Roles: []\nPermissions: []\n"
        for checks in ([granted, granted], [granted, denied, granted]):
            self.effective = checks
            with self.assertRaisesRegex(probe.auth.Blocked, "unexpected_effective_permissions"):
                self.withdraw()
            self.assertEqual(self.acl, probe._GRANTED)

    def test_single_denial_is_insufficient(self):
        self.get.side_effect = [None, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.withdraw()
        self.assertEqual(self.acl, probe._GRANTED)

    def test_restore_requires_effective_access_as_well_as_acl(self):
        granted = "Roles: [projectViewer]\nPermissions: [PROJECT_LIST_REPO]\n"
        denied = "Roles: []\nPermissions: []\n"
        self.effective = [granted, denied, denied, denied]
        with self.assertRaisesRegex(probe.auth.Blocked, "restore_unconfirmed"):
            self.withdraw()
        self.assertEqual(self.acl, probe._GRANTED)

    def test_refuses_absent_or_unrecognized_bindings(self):
        for self.acl in (probe._OWNER, probe._GRANTED + ("other",), ("other",)):
            with self.assertRaisesRegex(probe.auth.Blocked, "unexpected_baseline"):
                self.withdraw()
        self.assertFalse(self.actions)

    def test_restore_on_interruption_and_outage(self):
        for error in (KeyboardInterrupt, TimeoutError, ValueError):
            self.get.side_effect = error
            with self.assertRaises(error):
                self.withdraw()
            self.assertEqual(self.acl, probe._GRANTED)

    def test_no_grant_if_concurrent_change(self):
        def concurrent(*args, **kwargs):
            self.acl = ("changed",)
        self.get.side_effect = concurrent
        with self.assertRaisesRegex(probe.auth.Blocked, "restore_unconfirmed"):
            self.withdraw()
        self.assertEqual(self.actions, ["none"])


class PeerTests(unittest.TestCase):
    def test_check_restricted_peer_without_requesting_visible_metadata(self):
        with patch.object(probe.observer_access, "_permissions") as grants, \
                patch.object(probe.observer_access, "_hidden") as hidden, \
                patch.object(probe.native_review, "_grants") as legacy:
            probe._peer("cli", "peer", require_hidden=True)
            hidden.assert_called_once_with("cli", "peer")
            legacy.assert_not_called()
            self.assertEqual(grants.call_args_list, [
                call("cli", "peer", "project", probe._PROJECT, viewer=False),
                *(call("cli", "peer", "repo", name, "--project", probe._PROJECT)
                  for name in probe.observer_access._REPOS)])
            hidden.side_effect = probe.auth.Blocked("foreign_metadata_visible")
            with self.assertRaisesRegex(probe.auth.Blocked, "foreign_metadata_visible"):
                probe._peer("cli", "peer", require_hidden=True)
            legacy.assert_not_called()

    def test_legacy_requires_visible_but_ungranted_resources(self):
        with patch.object(probe, "_effective"), patch.object(probe.native_review, "_grants") as grants:
            probe._peer("cli", "peer", require_hidden=False)
            grants.assert_called_once_with("cli", "peer", probe._PROJECT, own=False)


class ResponseTests(unittest.TestCase):
    def test_require_exact_denial_and_no_cached_body(self):
        with patch.object(probe, "HTTPConnection") as connect:
            reply = connect.return_value.getresponse.return_value.__enter__.return_value
            reply.status, reply.read.return_value = 403, b""
            reply.getheader.return_value = "private, no-store"
            probe._snapshot("session", denied=True)
            for status, raw in ((200, b""), (503, b""), (403, b"data"), (302, b"")):
                reply.status, reply.read.return_value = status, raw
                with self.assertRaises(probe.auth.Blocked):
                    probe._snapshot("session", denied=True)
            reply.status, reply.read.return_value = 403, b""
            reply.getheader.return_value = "public"
            with self.assertRaises(probe.auth.Blocked):
                probe._snapshot("session", denied=True)
            self.assertEqual(connect.return_value.close.call_count, 6)

    def test_hidden_cli_diagnostics(self):
        with patch.object(probe, "run", side_effect=RuntimeError("private")), redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(["--runtime", ".", "check"]), 1)
            self.assertEqual(json.loads(out.getvalue()), dict(status="blocked", reason="review_or_restore_unverified"))
