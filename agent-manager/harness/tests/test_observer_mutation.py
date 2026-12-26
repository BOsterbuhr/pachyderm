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
STRICT = dict(require_hidden=True, require_sanitized_s3=True)
COMMIT = "23ebd2e584d49fcefac989a76971d35ec025db9b"


def commit_id(version):
    return "a" * 12 + "4" + str(version) * 19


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
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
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
        self.helper = None

    def restrict(self):
        self.helper = self.root / "bin/pam-observer-put"
        self.helper.parent.mkdir(mode=0o700)
        self.helper.touch(mode=0o700)
        self.homes = []
        self.preflight = self.enterContext(patch.object(probe.observer_access, "check", return_value=dict(
            status="verified", schema=3, sanitized_s3_required=True, server_git_commit=COMMIT,
            foreign_metadata_visible=False)))
        self.enterContext(patch.object(probe.native_review, "_receipt", side_effect=lambda root, project:
                                       dict(project=project, path="/receipt.json")))
        self.enterContext(patch.object(probe.native_access, "_pfs", return_value="verified"))
        self.controls = []

    @contextlib.contextmanager
    def robot(self, cli, admin):
        self.assertEqual((cli, admin), (self.cli, ADMIN))
        try:
            yield "robot:pam-check-test", WRITER
        finally:
            self.revoked = True

    def read(self, cli, *args, token=None):
        if self.helper and token in USERS:
            name = "reviewer" if token == VIEWER else "peer"
            own = probe.native_review.SCOPES[name][1]
            self.assertEqual(cli, probe.auth._ObserverCLI(self.cli, own))
            cli = cli.path
            if args == ("inspect", "project", own, "--raw"):
                grants = dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"])
                if self.fault == "missing_viewer":
                    grants = {}
                return json.dumps(dict(project=dict(name=own), auth_info=grants))
        self.assertEqual(cli, self.cli)
        if args[:2] == ("auth", "whoami"):
            expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%d %b %y %H:%M UTC")
            return f'You are "{USERS[token]}"\nsession expires: {expiry}\n'
        if args[0] == "version":
            version = dict(major=2, minor=12, micro=2)
            if not self.helper:
                return json.dumps(version) * 2
            fork = dict(version, additional="-pam.23ebd2e584d4", git_commit=COMMIT, git_tree_modified="false")
            client = version if self.fault == "stock_cli" else fork
            server = version if self.fault == "stock" else fork
            if self.fault == "dirty":
                server = dict(fork, git_tree_modified="true")
            return json.dumps(client) + json.dumps(server)
        if self.helper and token in USERS:
            if args == ("list", "project", "--raw"):
                return json.dumps(dict(project=dict(name=own)))
            if args == ("list", "repo", "--all-projects", "--raw"):
                return json.dumps(dict(repo=dict(project=dict(name=own), name="review-notes", type="user")))
            if args == ("list", "repo", "--project", PROJECT, "--raw"):
                return "{}" if self.fault == "visible_list" else ""
            if args[0] == "inspect" and not (self.viewer and token == VIEWER):
                self.assertIn(args, (("inspect", "project", PROJECT, "--raw"),
                                     ("inspect", "repo", "data", "--project", PROJECT, "--raw")))
                if self.fault == "unavailable":
                    raise probe.auth.Blocked("pachctl_failed")
                if self.fault != "visible":
                    raise probe.auth.MetadataDenied("metadata_denied")
        if self.helper and token == ADMIN and args[0] == "inspect":
            return json.dumps({args[1]: REPO if args[1] == "repo" else {"name": PROJECT}})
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
        cid = commit_id(self.version + int(self.revoked and self.fault == "head"))
        ref = dict(repo=REPO, id=cid)
        if args[:2] == ("wait", "commit"):
            return json.dumps(dict(commit=ref, finished="now"))
        content = probe._PFS if self.version == 1 else probe._S3
        if args[:2] == ("list", "file"):
            item = dict(file=dict(commit=ref, path="/sentinel.txt"), file_type="FILE", size_bytes=str(len(content)))
            return json.dumps(item) * (2 if self.revoked and self.fault == "extra_file" else 1)
        self.assertEqual(args[:3], ("get", "file", f"data@{cid}:/sentinel.txt"))
        return "tampered" if self.revoked and self.fault == "content" else content.decode()

    def write(self, args, *, cwd, env, input=None, stdin=None, capture_output, timeout):
        self.assertEqual(env, {"HOME": cwd, "PACH_CONFIG": str(Path(cwd) / "config")})
        ctx = json.loads(Path(env["PACH_CONFIG"]).read_text())["v2"]["contexts"]["pam"]
        token = ctx["session_token"]
        if self.helper and args[0] == str(self.helper):
            self.assertNotIn("project", ctx)
            name = {WRITER: "writer", VIEWER: "reviewer", PEER: "peer"}[token]
            self.assertEqual(args, [str(self.helper), PROJECT, name])
            self.assertEqual((stdin, input, capture_output, timeout), (subprocess.DEVNULL, None, True, 10))
            self.assertNotIn(cwd, self.homes)
            self.homes.append(cwd)
            self.assertEqual(Path(cwd).stat().st_mode & 0o777, 0o700)
            self.assertEqual(Path(env["PACH_CONFIG"]).stat().st_mode & 0o777, 0o600)
            self.mutations.append((token, "native_put"))
            if token == WRITER:
                self.assertTrue(self.writer)
                self.version = 1
                raw = b"repo_write_denied\n" if self.fault == "writer_denied" else b"written\n"
                return subprocess.CompletedProcess(args, 0, raw, b"")
            self.assertTrue(self.viewer and self.revoked and not self.writer)
            if self.fault == "helper_timeout":
                raise TimeoutError(token)
            raw = {"metadata": b"metadata_denied\n", "allowed": b"written\n",
                   "extra_output": b"repo_write_denied\nother\n"}.get(self.fault, b"repo_write_denied\n")
            return subprocess.CompletedProcess(args, int(self.fault == "exit"), raw,
                                               b"error" if self.fault == "stderr" else b"")
        self.assertEqual(args[:2], [str(self.cli), "--no-color"])
        self.assertEqual(args[-2:], ["--project", PROJECT])
        if self.helper:
            name = "reviewer" if token == VIEWER else "peer"
            self.assertEqual(ctx["project"], probe.native_review.SCOPES[name][1])
        else:
            self.assertNotIn("project", ctx)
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
        if self.helper and target["path"] == "/receipt.json":
            name = "reviewer" if principal == USERS[VIEWER] else "peer"
            self.assertEqual(probe.native_review.SCOPES[name][1], target["project"])
            if token is None:
                return "anonymous_rejected"
            self.assertEqual(principal, USERS[token])
            self.controls.append((token, self.mutations.count((token, "PUT"))))
            if self.controls[-1] == self.fault:
                return "mismatch"
            return "verified"
        if token is None:
            return "unavailable" if self.fault == "anonymous" else "anonymous_rejected"
        self.assertEqual(token, WRITER)
        return "mismatch" if self.fault == "readback" else "verified"

    def put(self, method, uri, *, body, headers):
        self.http.assert_called_with("127.0.0.1", 30600, timeout=10)
        token = headers["Authorization"].split("Credential=")[1].split("/")[0]
        self.assertEqual(method, "PUT")
        self.mutations.append((token, method))
        version = None
        if token == WRITER:
            self.assertTrue(self.writer)
            self.assertEqual((uri, body), (f"/master.data.{PROJECT}/sentinel.txt", probe._S3))
            self.version = 2
            status, raw = (500 if self.fault == "s3_control" else 200), b""
            if self.helper and self.fault != "writer_missing_version":
                version = commit_id(1 if self.fault == "writer_old_version" else self.version)
            if self.fault == "writer_body":
                raw = b"unexpected response"
        else:
            if self.fault == "version_id":
                version = "extra"
            self.assertTrue(self.viewer and self.revoked and not self.writer)
            self.assertEqual((uri, body), (f"/master.data.{PROJECT}/canary.txt", probe._CANARY))
            status = 403 if self.fault == "403" else 500
            raw = error_xml(uri, "Access Denied" if self.fault == "500" else denial(token))
            if self.helper and self.fault != "verbose":
                status = 403
                raw = (f"<Error><Code>AccessDenied</Code><Message>Access Denied</Message>"
                       f"<Resource>{uri}</Resource><RequestId>aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa</RequestId>"
                       "</Error>").encode()
                if self.fault == "resource":
                    raw = raw.replace(b"canary", b"sentinel")
        response = MagicMock(status=status)
        response.read.return_value = raw
        response.getheader.side_effect = {
            "Content-Length": str(len(raw)), "x-amz-version-id": version,
        }.get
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

    def test_restricted_native_writes_and_signed_controls(self):
        self.restrict()
        self.addCleanup(os.umask, os.umask(0o077))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = probe.main(["--runtime", str(self.root), "--project", PROJECT, "--probe-writes",
                               "--require-hidden-metadata", "--require-sanitized-s3"])
        self.assertEqual(code, 0, output.getvalue())
        self.preflight.assert_called_once_with(self.root, **STRICT)
        result = json.loads(output.getvalue())
        self.assertEqual(result, json.loads(self.report.read_text()))
        self.assertEqual(result["version"], "2.12.2-pam.23ebd2e584d4")
        self.assertEqual(result["server_git_commit"], COMMIT)
        self.assertEqual(result["schema"], 2)
        self.assertEqual(result["read_preflight_schema"], 3)
        self.assertEqual(result["sentinel"]["commit"], commit_id(2))
        self.assertTrue(result["unchanged"] and result["viewer_removed"] and result["writer_revoked"])
        self.assertFalse(result["foreign_metadata_visible"] or self.viewer or self.writer)
        self.assertEqual([r["profile"] for r in result["checks"]], ["reviewer", "peer"])
        self.assertTrue(all(r["signed_s3_before_after"] and r["s3_put"] == "access_denied_403"
                            and r["pfs_put"] == r["create_repo"] == "forbidden" for r in result["checks"]))
        self.assertEqual(self.controls, [(VIEWER, 0), (VIEWER, 1), (PEER, 0), (PEER, 1)])
        self.assertEqual([m for m in self.mutations if m[0] in USERS or m[0] == WRITER],
                         [(WRITER, "native_put"), (WRITER, "PUT")] +
                         [(t, op) for t in USERS for op in ("create", "native_put", "PUT")])
        self.assertTrue(all(not Path(home).exists() for home in self.homes))
        for secret in (ADMIN, WRITER, VIEWER, PEER, "@pam.local", str(self.root)):
            self.assertNotIn(secret, output.getvalue())

    def test_strict_writer_receipt_must_match_before_observer_attempts(self):
        self.restrict()
        for self.fault in ("writer_missing_version", "writer_old_version", "writer_body"):
            with self.subTest(fault=self.fault):
                self.revoked = False
                self.mutations.clear()
                with self.assertRaisesRegex(probe.auth.Blocked, "s3_control_receipt_mismatch"):
                    probe.run(self.root, PROJECT, **STRICT)
                self.assertTrue(self.revoked)
                self.assertFalse(self.writer or self.viewer or self.report.exists())
                self.assertEqual(self.mutations.count((WRITER, "PUT")), 1)
                self.assertFalse(any(m[0] in USERS for m in self.mutations))
                self.report.parent.rmdir()

    def test_legacy_writer_does_not_require_fork_receipt(self):
        self.fault = "writer_body"
        result = probe.run(self.root, PROJECT)
        self.assertEqual(result["sentinel"]["commit"], commit_id(2))

    def test_strict_modes_preflight_before_creation(self):
        self.restrict()
        for flag in STRICT:
            with self.assertRaisesRegex(probe.auth.Blocked, "invalid_check_mode"):
                probe.run(self.root, PROJECT, **{flag: True})
        self.preflight.assert_not_called()
        for self.fault in ("stock_cli", "stock", "dirty"):
            with self.assertRaisesRegex(probe.auth.Blocked, "version_mismatch"):
                probe.run(self.root, PROJECT, **STRICT)
        self.fault = "missing_viewer"
        with self.assertRaisesRegex(probe.auth.Blocked, "scope_mismatch"):
            probe.run(self.root, PROJECT, **STRICT)
        self.fault = None
        self.preflight.return_value["status"] = "blocked"
        with self.assertRaisesRegex(probe.auth.Blocked, "read_preflight_failed"):
            probe.run(self.root, PROJECT, **STRICT)
        self.assertFalse(self.report.parent.exists() or self.mutations)

    def test_unsafe_helper_rejected_before_preflight(self):
        self.restrict()
        for mode in (0o600, 0o755, 0o770):
            self.helper.chmod(mode)
            with self.assertRaisesRegex(probe.auth.Blocked, "unsafe_put_helper"):
                probe.run(self.root, PROJECT, **STRICT)
        self.helper.chmod(0o700)
        other = self.helper.with_name("other")
        self.helper.rename(other)
        self.helper.symlink_to(other)
        with self.assertRaisesRegex(probe.auth.Blocked, "unsafe_put_helper"):
            probe.run(self.root, PROJECT, **STRICT)
        self.helper.unlink()
        self.helper.hardlink_to(other)
        with self.assertRaisesRegex(probe.auth.Blocked, "unsafe_put_helper"):
            probe.run(self.root, PROJECT, **STRICT)
        self.preflight.assert_not_called()
        self.assertFalse(self.mutations)

    def test_strict_denials_cleanup_and_no_retry(self):
        self.restrict()
        failures = ("visible", "visible_list", "unavailable", "writer_denied", "peer_grant",
                    "metadata", "exit", "stderr", "allowed", "extra_output", "helper_timeout",
                    "verbose", "resource", "version_id", "head", "extra_file", "content",
                    (VIEWER, 0), (VIEWER, 1), (PEER, 0), (PEER, 1))
        for self.fault in failures:
            with self.subTest(fault=self.fault):
                self.revoked = False
                self.mutations.clear()
                with self.assertRaises((probe.auth.Blocked, TimeoutError, json.JSONDecodeError)):
                    probe.run(self.root, PROJECT, **STRICT)
                self.assertFalse(self.report.exists() or self.writer or self.viewer)
                if self.fault in ("visible", "visible_list", "unavailable", "peer_grant"):
                    self.assertFalse(self.revoked)
                else:
                    self.assertTrue(self.revoked)
                for token in USERS:
                    self.assertLessEqual(self.mutations.count((token, "native_put")), 1)
                    self.assertLessEqual(self.mutations.count((token, "PUT")), 1)
                if self.fault in ("metadata", "exit", "stderr", "allowed", "extra_output", "helper_timeout"):
                    self.assertNotIn((VIEWER, "PUT"), self.mutations)
                self.report.parent.rmdir()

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
