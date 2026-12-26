"""Privilege and cleanup boundaries of the operator-only pilot."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness import native_pilot as pilot


class NativePilotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.private = self.root / "native"
        self.private.mkdir(mode=0o700)
        self.pin = dict(deployment_id="a" * 32, id="b" * 32, namespace=pilot.SCOPE)
        for name, item in [("cluster", self.pin), ("admin", {"unexpected": True})]:
            path = self.private / (name + ".json")
            path.write_text(json.dumps(item))
            path.chmod(0o600)

    def test_unsafe_file_never_read(self):
        path = self.private / "cluster.json"
        self.assertEqual(pilot._private(path), self.pin)
        path.chmod(0o644)
        with self.assertRaises(pilot.Blocked):
            pilot._private(path)
        link = self.private / "link"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            pilot._private(link)

    def test_pin_checked_before_loading_admin_session(self):
        with patch.object(pilot, "PilotCluster"), patch.object(pilot.auth, "_read") as read:
            read.side_effect = [None, json.dumps(dict(self.pin, id="other"))]
            with self.assertRaisesRegex(pilot.Blocked, "cluster_mismatch"):
                pilot._admin(self.root)
            self.assertEqual(read.call_count, 2)
            self.assertTrue(all("token" not in c.kwargs for c in read.call_args_list))

    def test_failure_after_mint_removes_grant_then_revokes(self):
        trace = []

        def command(cli, *args, token):
            trace.append(args)
            if args[1] == "get-robot-token":
                return "a" * 32
            if args[1] == "whoami":
                return f'You are "robot:{trace[0][2]}"\nsession expires: synthetic\n'
            return ""

        with patch.object(pilot.auth, "_read", side_effect=command):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                with pilot.robot(None, "admin") as (principal, _):
                    with pilot._grant(None, "admin", principal, dict(project="pam-a", repo="evidence-a4")):
                        raise RuntimeError("stopped")
        self.assertEqual(trace[-2][4:6], ("none", principal))
        self.assertEqual(trace[-1], ("auth", "revoke", "--user", principal))

    def test_unknown_failure_does_not_prove_revocation(self):
        with patch.object(pilot.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=1, stdout=b"", stderr=b"connection refused")
            self.assertFalse(pilot._revoked("pachctl", "synthetic-secret"))
            self.assertNotIn("synthetic-secret", str(run.call_args))

    def test_expiry_response_cannot_prove_early_revocation(self):
        expired = b"error: token expiration is in the past\n"
        with patch.object(pilot.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=1, stdout=b"", stderr=expired)
            self.assertFalse(pilot._revoked("pachctl", "session"))
            self.assertTrue(pilot._revoked("pachctl", "session", allow_expired=True))
            for result in ((1, b"", expired + b"extra"), (1, b"", b"timeout"),
                           (1, b"identity", expired), (0, b"", expired)):
                code, out, err = result
                run.return_value = SimpleNamespace(returncode=code, stdout=out, stderr=err)
                self.assertFalse(pilot._revoked("pachctl", "session", allow_expired=True))

    def test_verified_reads_alone_do_not_prove_cleanup(self):
        from pach_harness import native_access
        access = Mock(return_value=dict(status="verified", pfs={}, s3={}))
        with patch.object(pilot, "robot") as manager, patch.object(pilot, "_grant"), \
                patch.object(native_access, "check", access), \
                patch.object(native_access, "_pfs", return_value="unavailable"):
            manager.return_value.__enter__.return_value = ("robot:pam-test", "fake")
            with self.assertRaisesRegex(pilot.Blocked, "grant_removal_unconfirmed"):
                pilot._matrix(None, None, None, None, {}, {}, {})
