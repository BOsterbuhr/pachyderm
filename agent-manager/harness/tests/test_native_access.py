"""Offline access probes. All process and HTTP calls are intercepted."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from pach_harness import native_access as access


TOKEN = "a" * 32
ROBOT = "robot:pam-synthetic"
DEPLOYMENT = "D" * 32
REPORT = b"synthetic test only"
OWN = dict(project="pam-live-03", repo="evidence-a4", path="/report.md",
           commit="1" * 12 + "4" + "1" * 19, sha256=hashlib.sha256(REPORT).hexdigest())
OTHER = dict(OWN, project="pam-live-02", commit="2" * 12 + "4" + "2" * 19)
SIBLING = dict(OWN, repo="evidence-a6", commit="3" * 12 + "4" + "3" * 19)
PROFILE = dict(deployment_id=DEPLOYMENT, principal=ROBOT, session_token=TOKEN, own=OWN, foreign=OTHER)
VERSION = b'{"major":2,"minor":12,"micro":2}'
ANON = b"error: no authentication token (try logging in)\n"


def denial(obj, permission):
    return (f"{ROBOT} is not authorized to perform this operation - needs permissions "
            f"[{permission}] on REPO {obj['project']}/{obj['repo']}. "
            "Run `pachctl auth roles-for-permission` to find roles that grant a given permission.")


def prefix(obj):
    return f"couldn't download /report.md from {obj['project']}/{obj['repo']}@{obj['commit']}: "


def pfs_error(obj):
    return (prefix(obj) + "get file: " + denial(obj, "REPO_READ") + "\n").encode()


def uri(obj):
    return f"/{obj['commit']}.master.{obj['repo']}.{obj['project']}/report.md"


def xml(obj, code="InternalError", message=None):
    message = message or denial(obj, "REPO_LIST_FILE")
    return (f"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<Error><Code>{code}</Code>"
            f"<Message>{message}</Message><Resource>{uri(obj)}</Resource>"
            "<RequestId>test</RequestId></Error>").encode()


def identity(principal=ROBOT, hours=1):
    expires = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%d %b %y %H:%M UTC")
    return f'You are "{principal}"\nsession expires: {expires}\n'.encode()


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "bin/pachctl"
        self.cli.parent.mkdir()
        self.cli.touch(mode=0o700)
        self.profile = self.root / "pilot.json"
        self.profile.touch(mode=0o600)
        self.profile.write_text(json.dumps(PROFILE))
        self.anonymous = ANON
        self.identity = identity()
        self.cluster = {"deployment_id": DEPLOYMENT}
        self.info = {"commit": {"id": OWN["commit"], "repo": {"name": OWN["repo"], "type": "user",
                                                             "project": {"name": OWN["project"]}}},
                     "finished": "2026-01-01T00:00:00Z"}
        self.files = {OWN["commit"]: (0, REPORT, b""), OTHER["commit"]: (1, b"", pfs_error(OTHER))}
        self.s3 = {uri(OWN): (200, OWN["commit"], REPORT), uri(OTHER): (500, None, xml(OTHER))}
        self.unsigned = (403, None, xml(OWN, "AccessDenied", "Access Denied"))
        self.cmds = []
        self.http = []
        self.homes = []
        self.enterContext(patch.object(subprocess, "run", side_effect=self.execute))
        self.enterContext(patch.object(access, "HTTPConnection", side_effect=self.connect))

    def execute(self, cmd, *, cwd, env, stdin, timeout, capture_output=False, stdout=None, stderr=None):
        self.assertEqual(cmd[:2], [str(self.cli), "--no-color"])
        self.assertNotIn(TOKEN, " ".join(cmd))
        self.assertEqual(set(env), {"HOME", "PACH_CONFIG"})
        self.assertEqual(env["HOME"], cwd)
        self.assertEqual(stdin, subprocess.DEVNULL)
        self.assertEqual(timeout, 10)
        path = Path(env["PACH_CONFIG"])
        self.assertEqual(path.parent, Path(cwd))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.homes.append(path.parent)
        cfg = json.loads(path.read_bytes())["v2"]
        self.assertFalse(cfg["metrics"])
        context = cfg["contexts"][cfg["active_context"]]
        self.assertEqual(context["pachd_address"], "grpc://127.0.0.1:30650")
        token = context.get("session_token")
        args = tuple(cmd[2:])
        self.cmds.append((args, token is not None))
        if not token:
            if args == ("version", "--raw", "--timeout", "5s"):
                return subprocess.CompletedProcess(cmd, 0, VERSION * 2, b"")
            if args == ("auth", "whoami"):
                return subprocess.CompletedProcess(cmd, 1, b"", self.anonymous)
            self.assertEqual(args, ("inspect", "cluster", "--raw"))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.cluster).encode(), b"")
        self.assertEqual(token, TOKEN)
        if args == ("auth", "whoami"):
            return subprocess.CompletedProcess(cmd, 0, self.identity, b"")
        if args[:2] == ("inspect", "commit"):
            self.assertEqual(args[2:], ("evidence-a4@" + OWN["commit"], "--project", "pam-live-03", "--raw"))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.info).encode(), b"")
        self.assertEqual(args[:2], ("get", "file"))
        self.assertEqual(args[3], "--project")
        self.assertTrue(args[2].endswith(":/report.md"))
        cid = args[2].split("@")[1].split(":")[0]
        code, body, error = self.files[cid]
        stdout.write(body)
        stderr.write(error)
        return subprocess.CompletedProcess(cmd, code)

    def connect(self, host, port, *, timeout):
        self.assertEqual((host, port, timeout), ("127.0.0.1", 30600, 10))
        conn = MagicMock()

        def request(method, path, *, headers):
            self.assertEqual(method, "GET")
            self.assertNotIn(TOKEN, path)
            self.http.append((path, bool(headers)))
            if headers:
                self.assertEqual(headers["Host"], "127.0.0.1:30600")
                self.assertIn("Credential=" + TOKEN + "/", headers["Authorization"])
                status, version, body = self.s3[path]
            else:
                self.assertEqual(path, uri(OWN))
                status, version, body = self.unsigned
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = status
            response.getheader.side_effect = {"x-amz-version-id": version,
                                              "Content-Length": str(len(body))}.get
            response.read.side_effect = lambda limit: body[:limit]
        conn.request.side_effect = request
        return conn

    def invoke(self, success=False):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = access.main(["--runtime", str(self.root), "--profile", str(self.profile)])
        self.assertEqual(code, 0 if success else 1)
        for secret in (TOKEN, ROBOT, str(self.root), REPORT.decode(), "untrusted"):
            self.assertNotIn(secret, output.getvalue())
        self.assertTrue(all(not home.exists() for home in self.homes))
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "verified" if success else "blocked")
        self.assertFalse(result["dispatch_authorized"])
        return result

    def test_direct_foreign_denial_after_positive_read(self):
        result = self.invoke(success=True)
        for channel in ("pfs", "s3"):
            self.assertEqual(result[channel], {"own": "verified", "foreign": "forbidden"})
        for offset, obj in enumerate((OWN, OTHER)):
            expected = ("get", "file", f"{obj['repo']}@{obj['commit']}:/report.md", "--project", obj["project"])
            self.assertEqual(self.cmds[5 + offset], (expected, True))
        self.assertEqual(self.http, [(uri(OWN), False), (uri(OWN), True), (uri(OTHER), True)])

    def test_sibling_checked_directly_on_both_paths(self):
        self.profile.write_text(json.dumps(PROFILE | {"sibling": SIBLING}))
        self.files[SIBLING["commit"]] = (1, b"", pfs_error(SIBLING))
        self.s3[uri(SIBLING)] = (500, None, xml(SIBLING))
        result = self.invoke(success=True)
        for channel in ("pfs", "s3"):
            self.assertEqual(result[channel], {"own": "verified", "foreign": "forbidden",
                                               "sibling": "forbidden"})
        self.assertIn((("get", "file", f"evidence-a6@{SIBLING['commit']}:/report.md",
                        "--project", OWN["project"]), True), self.cmds)
        self.assertIn((uri(SIBLING), True), self.http)

    def test_sibling_scope_must_be_a_distinct_owner_in_this_project(self):
        for bad in (None, OWN, dict(SIBLING, project=OTHER["project"]),
                    dict(SIBLING, repo=OWN["repo"]), dict(SIBLING, path="/another.md")):
            self.profile.write_text(json.dumps(PROFILE | {"sibling": bad}))
            self.invoke()
        self.assertFalse(self.cmds)
        self.assertFalse(self.http)

    def test_sibling_exposure_or_missing_target_blocks_even_if_foreign_denied(self):
        self.files[SIBLING["commit"]] = (1, b"", pfs_error(SIBLING))
        self.s3[uri(SIBLING)] = (500, None, xml(SIBLING))
        for channel, store, key, reply, outcome in (
            ("pfs", self.files, SIBLING["commit"], (0, REPORT, b""), "verified"),
            ("pfs", self.files, SIBLING["commit"], (1, b"", pfs_error(OTHER)), "unavailable"),
            ("s3", self.s3, uri(SIBLING), (200, SIBLING["commit"], REPORT), "verified"),
            ("s3", self.s3, uri(SIBLING), (404, None, xml(SIBLING, "NoSuchKey")), "not_found"),
            ("s3", self.s3, uri(SIBLING), (500, None, xml(OTHER)), "unverified"),
        ):
            with self.subTest(channel=channel, outcome=outcome), patch.dict(store, {key: reply}):
                result = access.check(self.root, **PROFILE, sibling=SIBLING)
                self.assertEqual(result["status"], "blocked")
                self.assertFalse(result["dispatch_authorized"])
                self.assertEqual(result[channel]["foreign"], "forbidden")
                self.assertEqual(result[channel]["sibling"], outcome)

    def test_sigv4_empty_get_vector(self):
        with patch.object(access, "datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
            headers = access._headers(uri(OWN), TOKEN)
        expected = "bdd53652c1c7145d5f88d2af3286d0c060cdd96c5b7f3bc6513045a332b6a1fc"
        self.assertTrue(headers["Authorization"].endswith("Signature=" + expected))

    def test_preflight_stops_before_credentials(self):
        self.anonymous = b"error: the auth service is not activated\n"
        self.assertEqual(self.invoke()["reason"], "auth_inactive")
        self.anonymous = ANON
        for bad in ({"paused": True}, {"pending_restart": True}, {"deployment_id": "another"}):
            self.cluster = {"deployment_id": DEPLOYMENT} | bad
            self.assertEqual(self.invoke()["reason"], "cluster_mismatch")
        self.assertFalse(any(sent for _, sent in self.cmds))
        self.assertFalse(self.http)

    def test_no_permanent_or_mismatched_identity(self):
        for wrong in (identity("pach:root"), identity(hours=25), identity(hours=-1),
                      f'You are "{ROBOT}"\n'.encode()):
            self.identity = wrong
            self.invoke()
        self.assertFalse(any(args[:2] == ("get", "file") for args, _ in self.cmds))
        self.assertFalse(self.http)

    def test_only_exact_private_profiles(self):
        self.profile.chmod(0o644)
        self.assertEqual(self.invoke()["reason"], "unsafe_profile")
        self.profile.chmod(0o600)
        self.profile.write_text('{"duplicate":1,"duplicate":1}')
        self.assertEqual(self.invoke()["reason"], "duplicate_field")
        other = self.root / "other.json"
        self.profile.rename(other)
        self.profile.symlink_to(other)
        self.invoke()
        self.assertFalse(self.cmds)
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            access.main(["--runtime", "x", "--profile", "unsafe", "--token", TOKEN])
        self.assertNotIn(TOKEN, err.getvalue())

    def test_reject_targets_before_any_calls(self):
        for patch_ in ({"project": "default"}, {"repo": "evidence-a11"}, {"path": "/../../report.md"},
                       {"commit": "master"}, {"commit": "1" * 32}, {"sha256": "b" * 63},
                       {"project": "pam-/path"}, {"extra": "untrusted"}):
            self.profile.write_text(json.dumps(PROFILE | {"own": OWN | patch_}))
            self.invoke()
        for bad in ({"foreign": OWN}, {"principal": "pach:root"}, {"endpoint": "untrusted"},
                    {"session_token": "untrusted"}):
            self.profile.write_text(json.dumps(PROFILE | bad))
            self.invoke()
        self.assertFalse(self.cmds)
        self.assertFalse(self.http)

    def test_wrong_or_open_commit_and_wrong_content_or_version(self):
        for bad in ({"finished": ""}, {"error": "untrusted"}, {"commit": {"id": OTHER["commit"]}}):
            with patch.dict(self.info, bad):
                self.assertEqual(self.invoke()["pfs"]["own"], "unverified")
        self.files[OWN["commit"]] = (0, b"untrusted", b"")
        self.assertEqual(self.invoke()["pfs"]["own"], "mismatch")
        self.files[OWN["commit"]] = (0, REPORT, b"")
        for wrong in ((200, OTHER["commit"], REPORT), (200, None, REPORT),
                      (200, OWN["commit"], b"untrusted")):
            self.s3[uri(OWN)] = wrong
            self.assertEqual(self.invoke()["s3"]["own"], "mismatch")

    def test_pfs_missing_unavailable_and_wrong_denial_do_not_pass(self):
        correct = pfs_error(OTHER)
        for body, error, expected in (
            (b"", (prefix(OTHER) + "file /report.md not found\n").encode(), "not_found"),
            (b"", b"unavailable", "unavailable"), (b"", pfs_error(OWN), "unavailable"),
            (b"", correct.replace(ROBOT.encode(), b"other"), "unavailable"),
            (b"", correct.replace(b"REPO_READ", b"REPO_WRITE"), "unavailable"),
            (b"partial", correct, "unverified"),
        ):
            self.files[OTHER["commit"]] = (1, body, error)
            self.assertEqual(self.invoke()["pfs"]["foreign"], expected)
        self.files[OTHER["commit"]] = (0, REPORT, b"")
        self.assertEqual(self.invoke()["pfs"]["foreign"], "verified")

    def test_s3_requires_exact_resource_and_native_denial(self):
        for code, body in ((403, xml(OTHER, "SignatureDoesNotMatch")),
                           (403, xml(OTHER, "AccessDenied", "Access Denied")),
                           (500, xml(OTHER, message="unavailable")), (500, xml(OWN)),
                           (500, xml(OTHER).replace(ROBOT.encode(), b"other")),
                           (500, xml(OTHER).replace(b"REPO_LIST_FILE", b"REPO_WRITE")),
                           (500, b"<Error>"), (500, b"<!DOCTYPE Error>" + xml(OTHER)),
                           (500, xml(OTHER).replace(b"</Error>", b"<Code>extra</Code></Error>")),
                           (302, b"untrusted"), (503, b"untrusted")):
            self.s3[uri(OTHER)] = (code, None, body)
            self.assertNotEqual(self.invoke()["s3"]["foreign"], "forbidden")
        self.s3[uri(OTHER)] = (404, None, xml(OTHER, "NoSuchKey"))
        self.assertEqual(self.invoke()["s3"]["foreign"], "not_found")
        self.s3[uri(OTHER)] = (200, OTHER["commit"], REPORT)
        self.assertEqual(self.invoke()["s3"]["foreign"], "verified")

    def test_s3_anonymous_success_or_redirect_blocks_signed_requests(self):
        for wrong in ((200, OWN["commit"], REPORT), (307, None, b"untrusted"),
                      (403, None, b"not the expected gateway")):
            self.unsigned = wrong
            self.invoke()
        self.assertFalse(any(signed for _, signed in self.http))

    def test_restricted_s3_records_wire_result_only_for_signed_exact_response(self):
        denied = xml(OWN, "AccessDenied", "Access Denied").replace(
            b">test<", b">aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa<")
        self.unsigned = self.s3[uri(OWN)] = (403, None, denied)
        self.assertEqual(access._s3(None, ROBOT, OWN, require_sanitized=True), "anonymous_rejected")
        self.assertEqual(access._s3(TOKEN, ROBOT, OWN), "unavailable")
        self.assertEqual(access._s3(TOKEN, ROBOT, OWN, require_sanitized=True), "access_denied_403")
        self.assertEqual(self.http, [(uri(OWN), False), (uri(OWN), True), (uri(OWN), True)])

        for response in (
                (500, None, denied), (403, OWN["commit"], denied),
                (403, None, denied.replace(uri(OWN).encode(), uri(OTHER).encode())),
                (403, None, denied.replace(b"AccessDenied", b"SignatureDoesNotMatch")),
                (403, None, denied.replace(b"Access Denied", b"Access Denied extra")),
                (403, None, denied.replace(b"<Error>", b'<Error principal="other">')),
                (403, None, denied.replace(b"</Error>", b"<Code>AccessDenied</Code></Error>")),
                (403, None, denied.replace(b"</Error>", b"<Detail>extra</Detail></Error>")),
                (403, None, denied.replace(b"</Error>", b"extra</Error>")),
                (403, None, denied.replace(b"-4aaa-", b"-oops-")),
                (403, None, denied[:-1])):
            self.s3[uri(OWN)] = response
            with self.subTest(response=response):
                self.assertNotEqual(access._s3(TOKEN, ROBOT, OWN, require_sanitized=True),
                                    "access_denied_403")

    def test_channel_timeouts_do_not_become_denials(self):
        with patch.object(access, "_download", side_effect=subprocess.TimeoutExpired([], 1)):
            self.assertEqual(self.invoke()["pfs"]["foreign"], "unavailable")
        with patch.object(access, "_get", side_effect=TimeoutError()):
            self.assertEqual(self.invoke()["s3"]["foreign"], "unverified")
