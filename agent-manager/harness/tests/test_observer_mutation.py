import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from pach_harness import observer_mutation as probe


PROJECT = "pam-tree-0123456789"
DEPLOYMENT = "d" * 32
ADMIN, WRITER, VIEWER, PEER = (char * 32 for char in "1234")
USERS = {VIEWER: "user:reviewer@pam.local", PEER: "user:peer@pam.local"}
REPO = {"project": {"name": PROJECT}, "name": "data", "type": "user"}


def denial(token, create=False):
    resource = f"[REPO_WRITE] on REPO {PROJECT}/data"
    if create:
        resource = f"[PROJECT_CREATE_REPO] on PROJECT {PROJECT}"
    return (f"{USERS[token]} is not authorized to perform this operation - needs permissions {resource}. "
            "Run `pachctl auth roles-for-permission` to find roles that grant a given permission.")


def error_xml(uri, message):
    return (f"<Error><Code>InternalError</Code><Resource>{uri}</Resource>"
            f"<Message>{message}</Message></Error>").encode()


class NativeDenialTests(unittest.TestCase):
    def test_create_repo_permission_denied_wrapper(self):
        text = ("rpc error: code = PermissionDenied desc = failed to create repo: "
                + denial(VIEWER, create=True) + "\n").encode()
        result = subprocess.CompletedProcess([], 1, b"", text)
        self.assertTrue(probe._denied(result, denial(VIEWER, create=True), create=True))
        self.assertFalse(probe._denied(result, denial(PEER, create=True), create=True))
        self.assertFalse(probe._denied(result, denial(VIEWER)))
        for malformed in (text.replace(b"PermissionDenied", b"Internal"), text + b"retry\n"):
            result = subprocess.CompletedProcess([], 1, b"", malformed)
            self.assertFalse(probe._denied(result, denial(VIEWER, create=True), create=True))


class ObserverMutationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "native").mkdir()
        for name, token in (("reviewer", VIEWER), ("peer", PEER)):
            probe.local_login._write(self.root / "native" / f"{name}-session.json",
                                     probe.local_login._config(DEPLOYMENT, token))
        self.mutations = []
        self.fault = None
        self.viewer = self.writer = self.revoked = False
        self.version = 0
        self.cli = self.root / "bin/pachctl"
        self.enterContext(patch.object(probe.native_pilot, "_admin", return_value=(self.cli, DEPLOYMENT, ADMIN)))
        self.enterContext(patch.object(probe.native_pilot, "robot", self.robot))
        self.enterContext(patch.object(probe.auth, "_read", self.read))
        self.enterContext(patch.object(probe.subprocess, "run", self.write))
        self.enterContext(patch.object(probe.native_access, "_s3", self.read_s3))
        self.http = self.enterContext(patch.object(probe, "HTTPConnection"))
        self.http.return_value.request.side_effect = self.put
        self.report = self.root / PROJECT / "observer-mutation.json"

    @contextlib.contextmanager
    def robot(self, cli, admin):
        self.assertEqual((cli, admin), (self.cli, ADMIN))
        try:
            yield "robot:pam-check-test", WRITER
        finally:
            self.revoked = True

    def read(self, cli, *args, token=None):
        self.assertEqual(cli, self.cli)
        if args[:2] == ("auth", "whoami"):
            expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%d %b %y %H:%M UTC")
            return f'You are "{USERS[token]}"\nsession expires: {expiry}\n'
        if args[0] == "version":
            return json.dumps(dict(major=2, minor=12, micro=2)) * 2
        if args[:2] == ("list", "project"):
            names = ["default", PROJECT] if self.fault == "collision" else ["default"]
            return "".join(json.dumps({"project": {"name": name}}) for name in names)
        self.assertIn(PROJECT, args)
        if token in USERS:
            own = ((self.viewer and token == VIEWER) or (token == PEER and self.fault == "peer_grant"))
            own = own and "project" in args
            info = {"roles": ["projectViewer"], "permissions": ["PROJECT_LIST_REPO"]} if own else {}
            if args[:2] == ("auth", "check"):
                return ("Roles: [projectViewer]\nPermissions: [PROJECT_LIST_REPO]\n" if own else
                        "Roles: []\nPermissions: []\n")
            self.assertEqual(args[0], "inspect")
            return json.dumps({args[1]: REPO if args[1] == "repo" else {"name": PROJECT}, "auth_info": info})
        self.assertEqual(token, ADMIN)
        if args[0] == "create":
            self.mutations.append(args)
            if self.fault == "lost_creation":
                raise TimeoutError
            return ""
        if args[:2] == ("auth", "set"):
            self.mutations.append(args)
            if args[2] == "repo":
                self.assertEqual(args[3:], ("data", args[4], "robot:pam-check-test", "--project", PROJECT))
                self.assertIn(args[4], ("repoWriter", "none"))
                self.writer = args[4] != "none"
            else:
                self.assertEqual(args[2:], ("project", PROJECT, args[4], USERS[VIEWER]))
                self.assertIn(args[4], ("projectViewer", "none"))
                self.viewer = args[4] != "none"
                if self.viewer and self.fault == "lost_grant":
                    raise TimeoutError
            return ""
        if args[:2] == ("auth", "get"):
            if args[2] == "repo":
                extra = "extra: [repoReader]\n" if self.fault == "extra" else ""
                return "pach:root: [repoOwner]\n" + extra
            return "pach:root: [projectOwner]\n" + ("user:reviewer@pam.local: [projectViewer]\n"
                                                     if self.viewer else "")
        if args[:2] == ("list", "repo"):
            return json.dumps({"repo": REPO}) * (2 if self.revoked and self.fault == "extra_repo" else 1)
        cid = "a" * 12 + "4" + str(self.version + int(self.revoked and self.fault == "head")) * 19
        ref = dict(repo=REPO, id=cid)
        if args[:2] == ("wait", "commit"):
            return json.dumps(dict(commit=ref, finished="now"))
        content = probe._PFS if self.version == 1 else probe._S3
        if args[:2] == ("list", "file"):
            item = dict(file=dict(commit=ref, path="/sentinel.txt"), file_type="FILE", size_bytes=str(len(content)))
            return json.dumps(item) * (2 if self.revoked and self.fault == "extra_file" else 1)
        self.assertEqual(args[:3], ("get", "file", f"data@{cid}:/sentinel.txt"))
        return "tampered" if self.revoked and self.fault == "content" else content.decode()

    def write(self, args, *, cwd, env, input, capture_output, timeout):
        self.assertEqual(env, {"HOME": cwd, "PACH_CONFIG": str(Path(cwd) / "config")})
        token = json.loads(Path(env["PACH_CONFIG"]).read_text())["v2"]["contexts"]["pam"]["session_token"]
        self.assertEqual(args[:2], [str(self.cli), "--no-color"])
        self.assertEqual(args[-2:], ["--project", PROJECT])
        self.assertNotIn(token, str(args))
        self.mutations.append((token, args[2]))
        if token == WRITER:
            self.assertTrue(self.writer)
            self.assertEqual(input, probe._PFS)
            self.assertEqual(args[2:-2], ["put", "file", "data@master:/sentinel.txt", "--file", "-"])
            self.version = 1
            return subprocess.CompletedProcess(args, int(self.fault == "positive"), b"", b"")
        self.assertTrue(self.viewer and self.revoked and not self.writer)
        create = args[2] == "create"
        self.assertEqual(args[2:-2], ["create", "repo", "canary"] if create else
                         ["put", "file", "data@master:/canary.txt", "--file", "-"])
        self.assertEqual(input, b"" if create else probe._CANARY)
        detail = denial(token, create)
        if self.fault == "transport":
            raise TimeoutError(token)
        raw = ("error: " + ("failed to create repo: " if create else "") + detail + "\n").encode()
        return subprocess.CompletedProcess(args, int(self.fault != args[2]), b"", raw)

    def read_s3(self, token, principal, target):
        if token is None:
            return "unavailable" if self.fault == "anonymous" else "anonymous_rejected"
        self.assertEqual(token, WRITER)
        return "mismatch" if self.fault == "readback" else "verified"

    def put(self, method, uri, *, body, headers):
        self.http.assert_called_with("127.0.0.1", 30600, timeout=10)
        token = headers["Authorization"].split("Credential=")[1].split("/")[0]
        self.assertEqual(method, "PUT")
        self.mutations.append((token, method))
        if token == WRITER:
            self.assertTrue(self.writer)
            self.assertEqual((uri, body), (f"/master.data.{PROJECT}/sentinel.txt", probe._S3))
            self.version = 2
            status, raw = (500 if self.fault == "s3_control" else 200), b""
        else:
            self.assertTrue(self.viewer and self.revoked and not self.writer)
            self.assertEqual((uri, body), (f"/master.data.{PROJECT}/canary.txt", probe._CANARY))
            status = 403 if self.fault == "403" else 500
            raw = error_xml(uri, "Access Denied" if self.fault == "500" else denial(token))
        response = MagicMock(status=status)
        response.read.return_value = raw
        response.getheader.return_value = str(len(raw))
        self.http.return_value.getresponse.return_value.__enter__.return_value = response

    def test_six_explicit_denials_and_scoped_controls(self):
        result = probe.run(self.root, PROJECT)
        self.assertEqual(json.loads(self.report.read_text()), result)
        self.assertEqual([c["profile"] for c in result["checks"]], ["reviewer", "peer"])
        self.assertFalse(self.writer or self.viewer)
        self.assertTrue(self.revoked)
        self.assertEqual([m for m in self.mutations if m[0] in USERS],
                         [(t, op) for t in USERS for op in ("create", "put", "PUT")])
        for secret in (ADMIN, WRITER, VIEWER, PEER, "@pam.local"):
            self.assertNotIn(secret, self.report.read_text())
        with self.assertRaises(probe.auth.Blocked):
            probe.run(self.root, PROJECT)

    def test_fresh_project_and_profile_required(self):
        for name in ("default", "pam-tree-1234567890/..", "pam-tree-abc", "../pilot", PROJECT):
            self.fault = "collision"
            with self.assertRaises(probe.auth.Blocked):
                probe.run(self.root, name)
        self.fault = None
        (self.root / "native/peer-session.json").chmod(0o644)
        with self.assertRaises(probe.auth.Blocked):
            probe.run(self.root, PROJECT)
        self.assertEqual(self.mutations, [])

    def test_fail_closed_and_revoke(self):
        for fault in ("lost_creation", "extra", "peer_grant", "positive", "anonymous", "s3_control",
                      "readback", "lost_grant", "create", "put", "403", "500", "transport",
                      "head", "extra_repo", "extra_file", "content"):
            with self.subTest(fault=fault):
                self.fault = fault
                self.revoked = False
                self.mutations.clear()
                with self.assertRaises((TimeoutError, probe.auth.Blocked, ValueError)):
                    probe.run(self.root, PROJECT)
                self.assertFalse(self.viewer or self.writer or self.report.exists())
                if fault == "lost_creation":
                    self.assertEqual(self.mutations, [("create", "project", PROJECT)])
                elif fault in ("extra", "peer_grant"):
                    self.assertFalse(any(m[0] in USERS or m[0] == WRITER for m in self.mutations))
                else:
                    self.assertTrue(self.revoked)
                self.report.parent.rmdir()

    def test_wrong_denial_never_accepted(self):
        uri = f"/master.data.{PROJECT}/canary.txt"
        for raw in (error_xml(uri, denial(PEER)), error_xml(uri + "x", denial(VIEWER)),
                    error_xml(uri, denial(VIEWER, True)), error_xml(uri, denial(VIEWER) + " details")):
            self.assertFalse(probe._s3_denied(500, raw, PROJECT, denial(VIEWER)))
        for text in ("Access Denied", denial(PEER), denial(VIEWER, True), denial(VIEWER) + "\nextra"):
            result = subprocess.CompletedProcess([], 1, b"", (text + "\n").encode())
            self.assertFalse(probe._denied(result, denial(VIEWER)))

    def test_cli_opt_in_and_private_error(self):
        args = ["--runtime", str(self.root), "--project", PROJECT]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            probe.main(args)
        self.assertFalse(self.mutations)
        self.fault = "transport"
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(probe.main([*args, "--probe-writes"]), 1)
        self.assertEqual(json.loads(output.getvalue()),
                         {"status": "blocked", "reason": "unverified_input_or_response"})
