"""Synthetic permission and transport responses only. Never contact the pilot."""

import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import observer_access as audit


class PublicDenialTests(unittest.TestCase):
    def test_current_project_is_independent_of_inspect_and_download_targets(self):
        calls = []

        def run(cmd, *, cwd, env, **kwargs):
            config = json.loads(Path(env["PACH_CONFIG"]).read_text())
            self.assertEqual(env, {"HOME": cwd, "PACH_CONFIG": str(Path(cwd) / "config")})
            ctx = config["v2"]["contexts"]["pam"]
            calls.append((ctx.get("project"), ctx.get("session_token"), cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch.object(audit.auth.subprocess, "run", side_effect=run):
            for name, token in TOKENS.items():
                cli = audit._user_cli(Path("/bin/pachctl"), name, True)
                own = audit.native_review.SCOPES[name][1]
                audit.auth._read(cli, "inspect", "project", audit._PROJECT, "--raw", token=token)
                audit.native_access._download(cli, token, "data@master:/report.md", audit._PROJECT)
                self.assertEqual(calls[-2:], [
                    (own, token, ["/bin/pachctl", "--no-color", "inspect", "project", audit._PROJECT, "--raw"]),
                    (own, token, ["/bin/pachctl", "--no-color", "get", "file", "data@master:/report.md",
                                  "--project", audit._PROJECT]),
                ])
                audit.auth._read(cli, "inspect", "cluster", "--raw")
                self.assertEqual(calls[-1][:2], (None, None))
                audit.auth._read(Path("/bin/pachctl"), "auth", "whoami", token=token)
                self.assertEqual(calls[-1][:2], (None, token))

    def test_fork_inspect_wrappers_are_command_specific(self):
        project = ("inspect", "project", "sample", "--raw")
        repo = ("inspect", "repo", "data", "--project", "sample", "--raw")
        detail = b"project metadata access denied\n"
        rpc = b"rpc error: code = PermissionDenied desc = repo metadata access denied\n"
        with patch.object(audit.auth.subprocess, "run") as run:
            for args, denial in ((project, detail), (repo, rpc)):
                run.return_value = subprocess.CompletedProcess([], 1, b"", denial)
                with self.assertRaises(audit.auth.MetadataDenied):
                    audit.auth._read("pachctl", *args, token="session")
                for command, code, stdout, stderr, token in (
                        (args, 1, b"", denial, None),
                        (args, 2, b"", denial, "session"),
                        (args, 1, b"data", denial, "session"),
                        (args, 1, b"", b"WARNING\n" + denial, "session"),
                        (args, 1, b"", denial + b"extra\n", "session"),
                        (args[:-1], 1, b"", denial, "session"),
                        (("list", *args[1:]), 1, b"", denial, "session"),
                        (args, 1, b"", detail if args == repo else rpc, "session"),
                        (args, 1, b"", rpc.replace(b"repo", b"project") if args == project
                         else b"repo metadata access denied\n", "session")):
                    run.return_value = subprocess.CompletedProcess([], code, stdout, stderr)
                    with self.assertRaisesRegex(audit.auth.Blocked, "^pachctl_failed$"):
                        audit.auth._read("pachctl", *command, token=token)

    def test_only_exact_caller_resource_and_status_count(self):
        denied = b"error: project metadata access denied\n"
        with patch.object(audit.auth.subprocess, "run") as run:
            for code, out, error, token, kind, accepted in (
                    (1, b"", denied, "session", "project", True),
                    (1, b"", b"error: rpc error: code = PermissionDenied desc = repo metadata access denied\n",
                     "session", "repo", True),
                    (1, b"", denied, None, "project", False),
                    (1, b"", denied, "session", "repo", False),
                    (1, b"data", denied, "session", "project", False),
                    (1, b"", denied + b"extra", "session", "project", False),
                    (2, b"", denied, "session", "project", False)):
                run.return_value = subprocess.CompletedProcess([], code, out, error)
                with self.assertRaises(audit.auth.Blocked) as failure:
                    audit.auth._read("pachctl", "inspect", kind, "sample", "--raw", token=token)
                self.assertIs(isinstance(failure.exception, audit.auth.MetadataDenied), accepted)


TOKENS = {"reviewer": "a" * 32, "peer": "b" * 32}
EMPTY = "Roles: []\nPermissions: []\n"
VIEWER = "Roles: [projectViewer]\nPermissions: [PROJECT_LIST_REPO]\n"
VERSION = json.dumps(dict(major=2, minor=12, micro=2))
FORK = dict(major=2, minor=12, micro=2, additional="-pam.ac6ffec0f923",
            git_commit="ac6ffec0f923fee34d77838e2ab15c5914d6c078", git_tree_modified="false")
FORK_PAIR = json.dumps(FORK) * 2
CONTENT = b"synthetic positive control"


class ObserverAccessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        native = self.root / "native"
        native.mkdir(mode=0o700)
        self.pin = dict(namespace="pam-e237-pilot", id="c" * 32, deployment_id="d" * 32)
        audit.local_login._write(native / "cluster.json", self.pin)
        for name, token in TOKENS.items():
            config = audit.local_login._config(self.pin["deployment_id"], token)
            audit.local_login._write(native / f"{name}-session.json", config)
        self.cluster = self.enterContext(patch.object(audit.local_login, "PilotCluster"))
        self.read = self.enterContext(patch.object(audit.auth, "_read", side_effect=self.pachctl))
        self.enterContext(patch.object(audit.native_review, "_read", self.read))
        self.receipt = self.enterContext(patch.object(audit.native_review, "_receipt",
                                                      side_effect=self.control))
        self.files = self.enterContext(patch.object(audit.native_access, "_download",
                                                    side_effect=self.download))
        self.get = self.enterContext(patch.object(audit.native_access, "_get", side_effect=self.s3))
        self.repo = EMPTY
        self.peer_project = EMPTY
        self.metadata = {}
        self.version = VERSION + VERSION
        self.bad_pfs = self.bad_s3 = None
        self.users = {v: "user:" + k + "@pam.local" for k, v in TOKENS.items()}

    def control(self, root, project):
        self.assertEqual(root, self.root)
        return dict(project=project, repo="review-notes", path="/receipt.json", commit="1" * 32,
                    sha256=hashlib.sha256(CONTENT).hexdigest())

    def pachctl(self, cli, *args, token=None):
        if isinstance(cli, audit.auth._ObserverCLI):
            if token:
                name = "reviewer" if token == TOKENS["reviewer"] else "peer"
                self.assertEqual(cli.project, audit.native_review.SCOPES[name][1])
                if args == ("inspect", "project", cli.project, "--raw"):
                    viewer = dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"])
                    return json.dumps(dict(project=dict(name=cli.project), auth_info=viewer))
            cli = cli.path
        self.assertEqual(cli, self.root / "bin/pachctl")
        if args == ("inspect", "cluster", "--raw"):
            return json.dumps(self.pin)
        if args == ("version", "--raw", "--timeout", "5s"):
            return self.version
        if args == ("auth", "whoami"):
            if token is None:
                return
            return f'You are "{self.users[token]}"\nsession expires: 01 Jan 60 00:00 UTC\n'
        self.assertIn(token, self.users)
        project = dict(name=audit._PROJECT)
        reviewer = token == TOKENS["reviewer"]
        if args == ("inspect", "project", audit._PROJECT, "--raw"):
            viewer = dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"])
            return json.dumps(dict(project=project, auth_info=viewer if reviewer else {}))
        if args[:2] == ("inspect", "repo"):
            self.assertEqual(args[3:], ("--project", audit._PROJECT, "--raw"))
            ref = dict(project=project, type="user", name=args[2])
            return json.dumps(dict(repo=ref, auth_info=self.metadata))
        if args == ("auth", "check", "project", audit._PROJECT):
            return VIEWER if reviewer else self.peer_project
        if args[:3] == ("auth", "check", "repo"):
            self.assertIn(args[3], audit._REPOS)
            self.assertEqual(args[4:], ("--project", audit._PROJECT))
            return self.repo
        if args[:2] == ("inspect", "commit"):
            ref = dict(project=dict(name=args[4]), name="review-notes", type="user")
            return json.dumps(dict(commit=dict(repo=ref, id="1" * 32), finished=True))
        self.fail("Unexpected pachctl operation")

    def download(self, cli, token, ref, project):
        if project != audit._PROJECT:
            return 0, CONTENT, b""
        if self.bad_pfs:
            return self.bad_pfs
        commit, path = ref.split(":")
        repo = commit.split("@")[0]
        detail = audit.native_access._denial(self.users[token], dict(project=project, repo=repo), "REPO_READ")
        error = f"couldn't download {path} from {project}/{commit}: get file: {detail}\n"
        return 1, b"", error.encode()

    def s3(self, uri, token):
        if token is None:
            return 403, None, (f"<Error><Resource>{uri}</Resource><Code>AccessDenied</Code>"
                               "<Message>Access Denied</Message></Error>").encode()
        if audit._PROJECT not in uri:
            return 200, "1" * 32, CONTENT
        if self.bad_s3:
            return self.bad_s3
        target = dict(project=audit._PROJECT, repo=uri.split(".")[2])
        detail = audit.native_access._denial(self.users[token], target, "REPO_LIST_FILE")
        return 500, None, (f"<Error><Resource>{uri}</Resource><Code>InternalError</Code>"
                           f"<Message>{detail}</Message></Error>").encode()

    def test_project_repo_permissions_and_all_nine_objects_for_each_user(self):
        with patch.object(audit.native_pilot, "_admin", side_effect=AssertionError("admin used")):
            report = audit.check(self.root)
        self.assertEqual(report["status"], "verified")
        self.assertTrue(report["foreign_metadata_visible"])
        self.assertFalse(report["write_probes_performed"])
        self.assertFalse(report["cluster_permissions_checked"])
        self.assertIn("REPO_ADD_PIPELINE_READER", report["mutation_permissions_absent"]["repo"])
        self.assertIn("PROJECT_SET_DEFAULTS", report["mutation_permissions_absent"]["project"])
        reviewer, peer = report["checks"]
        self.assertEqual(reviewer["project"], dict(roles=["projectViewer"], permissions=["PROJECT_LIST_REPO"]))
        self.assertEqual(peer["project"], dict(roles=[], permissions=[]))
        for row in (reviewer, peer):
            name = row["profile"]
            self.assertEqual(row["control"]["project"], audit.native_review.SCOPES[name][1])
            self.assertEqual(set(row["repos"]), set(audit._REPOS))
            self.assertEqual(len({(f["repo"], f["commit"]) for f in row["tree_reads"]}), 9)
            self.assertTrue(all(f["pfs"] == f["s3"] == "forbidden" for f in row["tree_reads"]))
            for value in (TOKENS[name], self.users[TOKENS[name]], CONTENT.decode()):
                self.assertNotIn(value, json.dumps(report))
        self.assertEqual(self.get.call_count, 22)
        self.assertEqual(self.files.call_count, 20)
        checks = [c for c in self.read.call_args_list if c.args[1:3] == ("auth", "check")]
        self.assertEqual(len(checks), 12)

    def hidden(self, cli, *args, token=None):
        if token == TOKENS["peer"]:
            if args[:2] in (("inspect", "project"), ("inspect", "repo")) and audit._PROJECT in args:
                raise audit.auth.MetadataDenied("metadata_denied")
            project = dict(name=audit.native_review.SCOPES["peer"][1])
            if args == ("list", "project", "--raw"):
                return json.dumps(dict(project=project))
            if args == ("list", "repo", "--all-projects", "--raw"):
                return json.dumps(dict(repo=dict(project=project, name="review-notes", type="user")))
            if args == ("list", "repo", "--project", audit._PROJECT, "--raw"):
                return ""
        return self.pachctl(cli, *args, token=token)

    def test_strict_requires_denied_inspection_and_filtered_catalogs(self):
        with self.assertRaisesRegex(audit.auth.Blocked, "foreign_metadata_visible"):
            audit.check(self.root, require_hidden=True)
        self.read.side_effect = self.hidden
        result = audit.check(self.root, require_hidden=True)
        self.assertIs(result["foreign_metadata_visible"], False)
        self.assertEqual(len(result["checks"][1]["tree_reads"]), 9)
        self.assertEqual(result["schema"], 2)

    def restricted_s3(self, uri, token):
        if token is not None and audit._PROJECT not in uri:
            return self.s3(uri, token)
        return 403, None, (f"<Error><Code>AccessDenied</Code><Message>Access Denied</Message>"
                           f"<Resource>{uri}</Resource>"
                           "<RequestId>aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa</RequestId></Error>").encode()

    def test_restricted_version_pin_before_session_reads(self):
        for delta in (dict(git_commit="a" * 40), dict(git_tree_modified="true"), dict(git_tree_modified=False),
                      dict(git_tree_modified=None), dict(additional=""), dict(micro=3), dict(micro=2.0)):
            for side in ("client", "server"):
                wrong = json.dumps(FORK | delta)
                self.version = wrong + json.dumps(FORK) if side == "client" else json.dumps(FORK) + wrong
                with self.subTest(side=side, delta=delta), self.assertRaisesRegex(audit.auth.Blocked,
                                                                                  "version_mismatch"):
                    audit.check(self.root, require_hidden=True, require_sanitized_s3=True)
        for self.version in (VERSION * 2, json.dumps(FORK) + VERSION, VERSION + json.dumps(FORK)):
            with self.assertRaisesRegex(audit.auth.Blocked, "version_mismatch"):
                audit.check(self.root, require_hidden=True, require_sanitized_s3=True)
        self.version = FORK_PAIR
        for hidden in (False, True):
            with self.assertRaisesRegex(audit.auth.Blocked, "version_mismatch"):
                audit.check(self.root, require_hidden=hidden)
        self.files.assert_not_called()
        self.get.assert_not_called()

    def test_restricted_s3_requires_both_flags_and_preserves_legacy_modes(self):
        with self.assertRaisesRegex(audit.auth.Blocked, "invalid_check_mode"):
            audit.check(self.root, require_sanitized_s3=True)
        self.cluster.assert_not_called()
        self.read.assert_not_called()
        self.read.side_effect = self.hidden
        self.version = FORK_PAIR
        with self.assertRaisesRegex(audit.auth.Blocked, "tree_file_denial_unconfirmed"):
            audit.check(self.root, require_hidden=True, require_sanitized_s3=True)
        self.version = VERSION * 2
        self.get.side_effect = self.restricted_s3
        for hidden in (False, True):
            with self.assertRaisesRegex(audit.auth.Blocked, "tree_file_denial_unconfirmed"):
                audit.check(self.root, require_hidden=hidden)

    def test_restricted_s3_brackets_each_users_signed_requests(self):
        self.version = FORK_PAIR
        self.read.side_effect = self.hidden
        self.get.side_effect = self.restricted_s3
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(audit.main(["--runtime", str(self.root), "--require-hidden-metadata",
                                         "--require-sanitized-s3"]), 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["schema"], 3)
        self.assertEqual(report["version"], "2.12.2-pam.ac6ffec0f923")
        self.assertEqual(report["server_git_commit"], FORK["git_commit"])
        # Include whoami, grant and catalog reads, plus every pinned file read.
        for invocation in self.read.call_args_list:
            if token := invocation.kwargs.get("token"):
                name = "reviewer" if token == TOKENS["reviewer"] else "peer"
                self.assertEqual(invocation.args[0].project, audit.native_review.SCOPES[name][1])
        for invocation in self.files.call_args_list:
            cli, token = invocation.args[:2]
            name = "reviewer" if token == TOKENS["reviewer"] else "peer"
            self.assertEqual(cli.project, audit.native_review.SCOPES[name][1])
        self.assertIs(report["sanitized_s3_required"], True)
        self.assertIs(report["foreign_metadata_visible"], False)
        self.assertEqual([row["profile"] for row in report["checks"]], list(TOKENS))
        expected = []
        for row in report["checks"]:
            name = row["profile"]
            token = TOKENS[name]
            self.assertNotIn(token, stdout.getvalue())
            self.assertIs(row["control"]["signed_s3_before_after"], True)
            self.assertEqual(len(row["tree_reads"]), 9)
            self.assertTrue(all(f["pfs"] == "forbidden" and f["s3"] == "access_denied_403"
                                for f in row["tree_reads"]))
            control = audit.native_access._uri(self.control(self.root, audit.native_review.SCOPES[name][1]))
            receipt = [(control, None), (control, token)]
            expected += receipt + [(audit.native_access._uri(t), token) for t in audit._targets()] + receipt
        self.assertEqual([c.args for c in self.get.call_args_list], expected)

    def test_restricted_s3_requires_same_target_native_denial(self):
        self.version = FORK_PAIR
        self.read.side_effect = self.hidden
        self.get.side_effect = self.restricted_s3
        first = audit._targets()[0]
        ref = "{repo}@{commit}:{path}".format(**first)
        _, _, error = self.download(None, TOKENS["reviewer"], ref, audit._PROJECT)
        for self.bad_pfs in (
                (0, CONTENT, b""), (1, b"", b""), (1, b"partial", error),
                (1, b"", error.replace(first["commit"].encode(), b"0" * 32)),
                (1, b"", error.replace(b"reviewer@", b"peer@")),
                (1, b"", error.replace(b"REPO_READ", b"REPO_WRITE"))):
            with self.subTest(response=self.bad_pfs):
                with self.assertRaisesRegex(audit.auth.Blocked, "tree_file_denial_unconfirmed"):
                    audit.check(self.root, require_hidden=True, require_sanitized_s3=True)

    def test_restricted_s3_requires_anonymous_rejection_after_reads(self):
        self.version = FORK_PAIR
        self.read.side_effect = self.hidden

        def response(uri, token):
            if token is None and self.get.call_count > 1:
                return 200, "1" * 32, CONTENT
            return self.restricted_s3(uri, token)

        self.get.side_effect = response
        with self.assertRaisesRegex(audit.auth.Blocked, "anonymous_s3_unconfirmed"):
            audit.check(self.root, require_hidden=True, require_sanitized_s3=True)

    def test_restricted_s3_rejects_failed_receipt_before_or_after_reads_for_either_user(self):
        self.version = FORK_PAIR
        self.read.side_effect = self.hidden
        for name, subject in TOKENS.items():
            for attempt in (1, 2):
                for failure in ((200, "1" * 32, b"wrong"), (200, None, CONTENT),
                                (403, None, b""), (404, None, b"missing"), None):
                    observed = 0

                    def response(uri, token):
                        nonlocal observed
                        if token == subject and audit._PROJECT not in uri:
                            observed += 1
                            if observed == attempt:
                                return failure or self.restricted_s3(uri, None)
                        return self.restricted_s3(uri, token)

                    self.get.side_effect = response
                    with self.subTest(name=name, attempt=attempt, failure=failure):
                        with self.assertRaisesRegex(audit.auth.Blocked, "read_matrix_mismatch"):
                            audit.check(self.root, require_hidden=True, require_sanitized_s3=True)
                        self.assertEqual(observed, attempt)

    def test_strict_incomplete_evidence_cannot_pass(self):
        for command, result in (
                (("inspect", "project"), audit.auth.Blocked("pachctl_failed")),
                (("inspect", "repo"), "{}"),
                (("list", "project"), ""),
                (("list", "project"), self.hidden(None, "list", "project", "--raw", token=TOKENS["peer"])
                 + json.dumps(dict(project=dict(name=audit._PROJECT)))),
                (("list", "repo", "--all-projects"),
                 self.hidden(None, "list", "repo", "--all-projects", "--raw", token=TOKENS["peer"])
                 + json.dumps(dict(repo=dict(project=dict(name=audit._PROJECT), name="tasks", type="user")))),
                (("list", "repo", "--all-projects"), ""),
                (("list", "repo", "--project"), "{}")):
            def read(cli, *args, token=None):
                if token == TOKENS["peer"] and args[:len(command)] == command:
                    if isinstance(result, Exception):
                        raise result
                    return result
                return self.hidden(cli, *args, token=token)
            self.read.side_effect = read
            with self.subTest(command=command), self.assertRaises(audit.auth.Blocked):
                audit.check(self.root, require_hidden=True)

    def test_implicit_pipeline_administration_or_unexpected_grants_block(self):
        for self.repo in ("Roles: [repoReader]\nPermissions: [REPO_ADD_PIPELINE_READER]\n",
                          EMPTY + "unverified", "", "Roles: []\nPermissions: [REPO_WRITE]\n"):
            with self.assertRaisesRegex(audit.auth.Blocked, "unexpected_effective_permissions"):
                audit.check(self.root)
        self.repo = EMPTY
        self.peer_project = VIEWER
        with self.assertRaisesRegex(audit.auth.Blocked, "unexpected_effective_permissions"):
            audit.check(self.root)

    def test_missing_or_inconsistent_inspection_never_counts_as_no_grant(self):
        for self.metadata in (None, dict(permissions=["REPO_DELETE"]), dict(roles=["repoOwner"])):
            with self.assertRaises(audit.auth.Blocked):
                audit.check(self.root)
        self.files.assert_not_called()

    def test_positive_control_must_read_the_pinned_receipt(self):
        self.files.side_effect = lambda *_: (0, b"other bytes", b"")
        with self.assertRaisesRegex(audit.auth.Blocked, "read_matrix_mismatch"):
            audit.check(self.root)

    def test_errors_and_successes_cannot_supply_tree_denial_evidence(self):
        for self.bad_s3 in ((500, None, b"failed"), (404, None, b"missing"), (200, None, CONTENT)):
            with self.assertRaisesRegex(audit.auth.Blocked, "tree_file_denial_unconfirmed"):
                audit.check(self.root)
        self.bad_s3 = None
        for self.bad_pfs in ((1, b"", b"permission denied"), (0, CONTENT, b"")):
            with self.assertRaisesRegex(audit.auth.Blocked, "tree_file_denial_unconfirmed"):
                audit.check(self.root)

    def test_swapped_user_and_version_mismatch_block(self):
        self.users[TOKENS["reviewer"]] = "user:peer@pam.local"
        with self.assertRaisesRegex(audit.auth.Blocked, "wrong_session_principal"):
            audit.check(self.root)
        self.version = VERSION
        with self.assertRaisesRegex(audit.auth.Blocked, "version_mismatch"):
            audit.check(self.root)
        self.files.assert_not_called()

    def test_subprocess_failure_report_excludes_private_text(self):
        self.files.side_effect = subprocess.TimeoutExpired(TOKENS["reviewer"], 5)
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(audit.main(["--runtime", str(self.root)]), 1)
        self.assertEqual(json.loads(stdout.getvalue()),
                         dict(status="blocked", reason="unverified_input_or_response"))
