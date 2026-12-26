"""Pachyderm 2.12.2 preflight contracts. No executable or service is invoked."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import pach_auth


OWN, OTHER = "pam-d-0123456789", "pam-d-9876543210"
PROFILE = dict(project=OWN, other_project=OTHER, deployment_id="D" * 32,
               principal="user:reviewer@example.org", idp_id="corp",
               session_token="a" * 32, idp_token="b" * 32)
VERSION = b'{"major":2,"minor":12,"micro":2}'
IDENTITY = b'You are "user:reviewer@example.org"\nsession expires: 01 Jan 60 00:00 UTC\n'
PROJECT = dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"])
REPO = dict(roles=["repoReader"], permissions=[
    "PIPELINE_LIST_JOB", "REPO_ADD_PIPELINE_READER", "REPO_INSPECT_COMMIT",
    "REPO_INSPECT_FILE", "REPO_LIST_BRANCH", "REPO_LIST_COMMIT",
    "REPO_LIST_FILE", "REPO_READ", "REPO_REMOVE_PIPELINE_READER"])


def ok(data):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return subprocess.CompletedProcess([], 0, raw, b"")


def error(data):
    return subprocess.CompletedProcess([], 1, b"", data)


def repo_info(project, repo, grants):
    return ok(dict(repo=dict(project={"name": project}, name=repo, type="user"), auth_info=grants))


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "bin/pachctl"
        self.cli.parent.mkdir()
        self.cli.touch(mode=0o700)
        self.profile = self.root / "operator.json"
        self.profile.touch(mode=0o600)
        self.profile.write_text(json.dumps(PROFILE))
        self.homes = []
        self.commands = []
        self.responses = {
            ("version", "--raw", "--timeout", "5s"): ok(VERSION * 2),
            ("anonymous",): error(b"error: no authentication token (try logging in)\n"),
            ("inspect", "cluster", "--raw"): ok({"deployment_id": PROFILE["deployment_id"]}),
            ("auth", "whoami"): ok(IDENTITY),
            ("idp", "list-connector"): ok(b"corp - Pilot SSO (oidc)\n"),
        }
        for name in (OWN, OTHER):
            self.responses["inspect", "project", name, "--raw"] = ok(
                dict(project={"name": name}, auth_info=PROJECT if name == OWN else {}))
            for repo in ("tasks", "review-notes"):
                self.responses["inspect", "repo", repo, "--project", name, "--raw"] = repo_info(
                    name, repo, REPO if name == OWN else {})
        self.enterContext(patch("pach_harness.pach_auth.subprocess.run", side_effect=self.execute))

    def execute(self, cmd, *, env, cwd, stdin, capture_output, timeout):
        self.assertEqual(cmd[:2], [str(self.cli), "--no-color"])
        self.assertEqual(set(env), {"HOME", "PACH_CONFIG"})
        self.assertEqual(stdin, subprocess.DEVNULL)
        self.assertTrue(capture_output)
        self.assertEqual(timeout, 10)
        self.assertEqual(env["HOME"], cwd)
        path = Path(env["PACH_CONFIG"])
        self.assertEqual(path.parent, Path(cwd))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(path.parent, self.homes)
        self.homes.append(path.parent)
        args = tuple(cmd[2:])
        if args == ("auth", "whoami") and ("anonymous",) not in self.commands:
            args = ("anonymous",)
        self.commands.append(args)
        context = {"pachd_address": "grpc://127.0.0.1:30650"}
        if args[0] == "idp":
            context["session_token"] = PROFILE["idp_token"]
        elif args[0] == "auth" or args[:2] in (("inspect", "project"), ("inspect", "repo")):
            context["session_token"] = PROFILE["session_token"]
        self.assertEqual(json.loads(path.read_bytes()), {"v2": {
            "active_context": "pam", "active_enterprise_context": "pam",
            "metrics": False, "contexts": {"pam": context}}})
        response = self.responses[args]
        if isinstance(response, Exception):
            raise response
        return response

    def invoke(self, *, profile=True, project=OWN, expected=1):
        self.commands.clear()
        args = ["--runtime", str(self.root), "--project", project]
        if profile:
            args.extend(["--profile", str(self.profile)])
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = pach_auth.main(args)
        self.assertEqual(code, expected)
        for value in (PROFILE["session_token"], PROFILE["idp_token"], PROFILE["principal"],
                      "untrusted", str(self.root)):
            self.assertNotIn(value, output.getvalue())
        self.assertTrue(all(not p.exists() for p in self.homes))
        result = json.loads(output.getvalue())
        if expected:
            self.assertEqual(result["status"], "blocked")
        return result

    def test_invalid_arguments_never_echo_unknown_flags_or_values(self):
        for extra in (["--sentinel-flag", "sentinel-value"], ["--sentinel-flag=sentinel-value"],
                      ["sentinel-value"], ["--help=sentinel-value"]):
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit) as exc:
                pach_auth.main(["--runtime", str(self.root), "--project", OWN, *extra])
            self.assertEqual(exc.exception.code, 2)
            self.assertNotIn("sentinel", output.getvalue())
            self.assertFalse(self.commands)

    def test_default_refuses_disabled_and_anonymous_without_sending_credentials(self):
        for response, reason in (
            (error(b"error: the auth service is not activated\n"), "auth_inactive"),
            (error(b"error: no authentication token (try logging in)\n"), "profile_required"),
            (ok(IDENTITY), "anonymous_check_failed"),
            (error(b"untrusted"), "anonymous_check_failed"),
        ):
            self.responses["anonymous",] = response
            self.assertEqual(self.invoke(profile=False)["reason"], reason)
            self.assertEqual(len(self.commands), 2)

    def test_scoped_native_success_is_not_dispatch_authority(self):
        result = self.invoke(expected=0)
        self.assertEqual(result["status"], "native_scope_verified")
        self.assertFalse(result["dispatch_authorized"])
        self.assertTrue({"issuer", "audience", "direct_pfs", "s3"} <= set(result["unverified"]))
        self.assertCountEqual(self.commands, self.responses.keys())

    def test_wrong_endpoint_version_or_paused_never_gets_profile_credentials(self):
        self.invoke(project="default")
        self.assertFalse(self.commands)
        for cluster in ({"deployment_id": "X" * 32}, {"paused": True}, {"pending_restart": True}):
            self.responses["inspect", "cluster", "--raw"] = ok(
                {"deployment_id": PROFILE["deployment_id"]} | cluster)
            self.assertEqual(self.invoke()["reason"], "cluster_mismatch")
            self.assertEqual(len(self.commands), 3)
        for raw in (VERSION, VERSION * 3, VERSION.replace(b"12", b"13") + VERSION):
            self.responses["version", "--raw", "--timeout", "5s"] = ok(raw)
            self.invoke()
            self.assertEqual(len(self.commands), 1)

    def test_private_profile_required_before_inspection(self):
        for override in ({"principal": "pach:root"}, {"principal": "user:kilgore@kilgore.trout"},
                         {"other_project": OWN}, {"project": OTHER}, {"other_project": "default"},
                         {"idp_token": PROFILE["session_token"]}, {"extra": "untrusted"}):
            self.profile.write_text(json.dumps(PROFILE | override))
            self.invoke()
            self.assertEqual(len(self.commands), 2)
        self.profile.write_text(json.dumps(PROFILE))
        self.profile.chmod(0o644)
        self.assertEqual(self.invoke()["reason"], "unsafe_profile")
        renamed = self.profile.rename(self.root / "target")
        renamed.chmod(0o600)
        self.profile.symlink_to(renamed)
        self.invoke()
        self.assertEqual(len(self.commands), 2)

    def test_wrong_identity_expired_session_and_revocation(self):
        for reply in (ok(IDENTITY.replace(b"reviewer", b"other")), ok(IDENTITY + IDENTITY),
                      ok(IDENTITY.replace(b"Jan 60", b"Jan 20")), error(b"untrusted"),
                      subprocess.TimeoutExpired("untrusted", 10)):
            self.responses["auth", "whoami"] = reply
            self.invoke()
            self.assertNotIn(("idp", "list-connector"), self.commands)

    def test_unverified_or_mock_connector_never_qualifies(self):
        for reply in (ok(b""), error(b"untrusted"), ok(b"corp - test (mockPassword)\n"),
                      ok(b"other - Pilot (oidc)\n"),
                      ok(b"corp - Pilot (oidc)\ntest - untrusted (mockPassword)\n")):
            self.responses["idp", "list-connector"] = reply
            self.invoke()
            self.assertEqual(self.commands[-1], ("idp", "list-connector"))

    def test_project_identity_and_permissions_are_exact(self):
        for response in (ok(dict(project={"name": OTHER}, auth_info=PROJECT)),
                         ok(dict(project={"name": OWN})),
                         ok(dict(project={"name": OWN}, auth_info=PROJECT | {"roles": ["projectOwner"]})),
                         ok(dict(project={"name": OWN}, auth_info={"roles": ["projectViewer"]})),
                         ok(b'{"auth_info":{},"auth_info":{}}')):
            self.responses["inspect", "project", OWN, "--raw"] = response
            self.invoke()

    def test_extra_repo_role_or_missing_job_permission_blocks(self):
        for changes in ({"roles": ["repoReader", "repoWriter"]},
                        {"permissions": REPO["permissions"][1:]},
                        {"permissions": REPO["permissions"] + ["REPO_WRITE"]}):
            self.responses["inspect", "repo", "review-notes", "--project", OWN, "--raw"] = (
                repo_info(OWN, "review-notes", REPO | changes))
            self.assertEqual(self.invoke()["reason"], "scope_mismatch")

    def test_foreign_resource_must_exist_with_explicit_empty_auth_info(self):
        for key in self.responses:
            if OTHER not in key:
                continue
            current = self.responses[key]
            info = json.loads(current.stdout)
            for response in (error(b"untrusted"), ok(info | {"auth_info": None}),
                             ok(info | {"auth_info": REPO}), ok(info | {"auth_info": {"roles": ["x"]}}),
                             ok({k: v for k, v in info.items() if k != "auth_info"}),
                             repo_info(OWN, "tasks", {})):
                self.responses[key] = response
                self.invoke()
                self.assertNotIn(("idp", "list-connector"), self.commands)
            self.responses[key] = current
