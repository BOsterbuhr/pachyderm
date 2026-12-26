from contextlib import nullcontext, redirect_stdout
from copy import copy
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from pach_harness import child_probe as probe
from pach_harness.live_pach import PachError, _sha


class ReportClient:
    project = "pam-tree-0123456789"
    _ref = probe.LivePach._ref

    def __init__(self):
        self.files = {}
        self.attempts = 0
        self.lose_finish = False

    def _write(self, repo, path, body):
        self.attempts += 1
        commit = f"{self.attempts:012d}4" + "1" * 19
        self.before_upload(self.project, None, repo, commit, len(body), _sha(body))
        self.files[repo, commit, path] = body
        if self.lose_finish:
            raise PachError("private")
        return commit

    def _read(self, repo, commit, path, binding):
        body = self.files[repo, commit, path]
        if binding != (len(body), _sha(body)):
            raise PachError("corrupt readback")
        return {}, body


class ChildProbeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.client = ReportClient()
        self.robots = {actor: probe.RobotCredentials(project=self.client.project,
                       deployment_id="d"*32, session_token=str(index)*32,
                       principal="robot:pam-check-" + str(index)*24)
                       for index, actor in enumerate(("a1", "a4", "a6"), 1)}
        self.options = dict(tenant="synthetic", project=self.client.project, run_id="b"*32,
                            budget=probe._LIMIT,
                            actors={a: (r.principal, None if a == "a1" else "a1")
                                    for a, r in self.robots.items()})
        self.clients = self.enterContext(patch.object(probe, "_client", return_value=self.client))

    def test_unsupported_role_blocks_before_creating_project(self):
        args = ["--native", "--runtime", str(self.folder), "--project", self.client.project, "--file-reader"]
        with patch.object(probe.native_pilot, "_admin", return_value=("cli", "d"*32, "admin")), \
                patch.object(probe.auth, "_read", return_value="repoReader\nrepoWriter") as read, \
                patch.object(probe.native_dispatch, "session") as provision, redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(args), 1)
        self.assertEqual(json.loads(out.getvalue()), dict(status="blocked", reason="file_reader_unavailable",
                                                         requested_parent_role="repoFileReader"))
        read.assert_called_once_with("cli", "auth", "roles-for-permission", "REPO_READ", token="admin")
        provision.assert_not_called()
        self.assertFalse((self.folder / self.client.project).exists())

    def test_reader_permissions_are_exact_and_have_no_pipeline_grants(self):
        expected = {"REPO_READ", "REPO_INSPECT_COMMIT", "REPO_LIST_COMMIT", "REPO_LIST_BRANCH",
                    "REPO_LIST_FILE", "REPO_INSPECT_FILE"}
        self.assertEqual(probe._FILE_PERMISSIONS, expected)
        allowed = dict.fromkeys(probe._EVIDENCE, "repoFileReader")

        def inspect(_, kind, resource, flag):
            if kind == "project":
                return json.dumps(dict(project=dict(name=resource), auth_info={}))
            role = allowed.get(resource)
            grants = dict(roles=[role], permissions=sorted(expected)) if role else {}
            if resource == changed:
                grants = extra
            return json.dumps(dict(repo=self.client._ref(resource, "")["repo"], auth_info=grants))

        self.client._cmd = inspect
        changed = None
        probe._check_roles(self.client, allowed, pipeline=True)
        for changed, extra in (
                ("evidence-a4", dict(roles=["repoReader"], permissions=sorted(expected))),
                ("evidence-a6", dict(roles=["repoFileReader"], permissions=sorted(expected)[1:])),
                ("evidence-a6", dict(roles=["repoFileReader"], permissions=sorted(probe.auth._READER))),
                ("tasks", dict(roles=["repoFileReader"], permissions=sorted(expected))),
                ("review-notes", dict(roles=["repoWriter"], permissions=sorted(probe._WRITER)))):
            with self.subTest(repo=changed, grants=extra), self.assertRaises(probe.auth.Blocked):
                probe._check_roles(self.client, allowed, pipeline=True)

    def test_rejected_file_role_is_cleaned_up_without_fallback(self):
        with patch.object(probe.auth, "_read", side_effect=[probe.auth.Blocked("unsupported"), ""]) as read:
            with self.assertRaisesRegex(probe.auth.Blocked, "unsupported"), \
                    probe._repo_grant(None, "admin", self.robots["a1"], "evidence-a4", "repoFileReader"):
                self.fail("unavailable grant was accepted")
        self.assertEqual([call.args[5] for call in read.call_args_list], ["repoFileReader", "none"])

    def test_restricted_negatives_require_exact_self_permissions(self):
        robot = self.robots["a1"]
        self.client._credentials, self.client.pachctl, self.client.probe = robot, "cli", Mock()
        self.client._cmd = Mock(side_effect=AssertionError("metadata is restricted"))
        with patch.object(probe.auth, "_read", return_value="Roles: []\nPermissions: []\n") as read:
            probe._check_roles(self.client, {}, pipeline=True, restricted=True)
            self.assertEqual(read.call_args_list, [
                call("cli", "auth", "check", "project", robot.project, token=robot.session_token),
                *(call("cli", "auth", "check", "repo", name, "--project", robot.project,
                       token=robot.session_token) for name in (*probe._EVIDENCE, "tasks", "review-notes"))])
            self.assertEqual(self.client.probe.call_count, 5)
            for raw in ("", "Roles: []\nPermissions: []", "Roles: []\nPermissions: [REPO_READ]\n",
                        "Roles: [projectViewer]\nPermissions: []\n"):
                read.return_value = raw
                with self.assertRaisesRegex(probe.auth.Blocked, "scope_mismatch"):
                    probe._check_roles(self.client, {}, pipeline=True, restricted=True)

    def test_publisher_must_remain_project_writer_and_pipeline_owner(self):
        def inspect(_, kind, name, flag):
            if kind == "project":
                grants = dict(roles=[project_role], permissions=["PROJECT_LIST_REPO", "PROJECT_CREATE_REPO"])
                return json.dumps(dict(project=dict(name=name), auth_info=grants))
            role = roles.get(name)
            info = dict(roles=[role], permissions=sorted(probe._GRANTS[role])) if role else {}
            return json.dumps(dict(repo=self.client._ref(name, "")["repo"], auth_info=info))

        self.client._cmd = inspect
        roles = dict.fromkeys(("tasks", "review-notes"), "repoOwner")
        project_role = "projectWriter"
        probe._check_publisher(self.client, pipeline=True)
        for repo, role in (("tasks", "repoWriter"), ("evidence-a4", "repoReader")):
            with patch.dict(roles, {repo: role}), self.assertRaises(probe.auth.Blocked):
                probe._check_publisher(self.client, pipeline=True)
        project_role = "projectOwner"
        with self.assertRaises(probe.auth.Blocked):
            probe._check_publisher(self.client, pipeline=True)

    def test_only_parent_role_changes_and_matrix_remains_strict(self):
        publisher = replace(self.robots["a1"], principal="robot:pam-publisher", session_token="9"*32)
        grants = {}
        assigned = []

        def read(cli, *args, token):
            if args[:2] == ("auth", "check"):
                self.assertTrue(mode)
                who, = (robot.principal for robot in self.robots.values() if robot.session_token == token)
                self.assertNotIn((who, args[3]), grants)
                return "Roles: []\nPermissions: []\n"
            if args[:3] == ("auth", "get", "repo"):
                return "pach:root: [repoOwner]"
            if args[:3] == ("auth", "set", "repo"):
                repo, role, who = args[3:6]
                if role == "none":
                    del grants[who, repo]
                else:
                    grants[who, repo] = role
                    assigned.append((who, repo, role))

        def client(cli, robot):
            scoped = copy(self.client)
            scoped.pachctl, scoped._credentials, scoped.probe = cli, robot, Mock()

            def inspect(_, kind, name, flag):
                if mode and robot != publisher:
                    self.assertIn((robot.principal, name), grants)
                if kind == "project":
                    info = dict(roles=["projectWriter"], permissions=["PROJECT_CREATE_REPO", "PROJECT_LIST_REPO"])
                    return json.dumps(dict(project=dict(name=name), auth_info=info if robot == publisher else {}))
                role = grants.get((robot.principal, name))
                info = dict(roles=[role], permissions=sorted(probe._GRANTS[role])) if role else {}
                return json.dumps(dict(repo=scoped._ref(name, "")["repo"], auth_info=info))

            scoped._cmd = inspect
            return scoped

        self.clients.side_effect = client
        self.enterContext(patch.object(probe.auth, "_read", side_effect=read))
        self.enterContext(patch.object(probe.RobotCredentials, "_verify"))
        for mode, expected in ((False, "repoReader"), (True, "repoFileReader")):
            directory = self.folder / str(mode)
            directory.mkdir(mode=0o700)
            assigned.clear()
            robots = [nullcontext((r.principal, r.session_token)) for r in self.robots.values()]
            with patch.object(probe.native_pilot, "robot", side_effect=robots), patch.object(probe, "_probe") as check:
                result = probe._exercise(directory, None, publisher.deployment_id, "admin", client(None, publisher),
                                         publisher, None, file_reader=mode)
            self.assertEqual(grants, {})
            self.assertEqual(len(assigned), 4)
            for actor in ("a4", "a6"):
                repo = "evidence-" + actor
                self.assertIn((self.robots[actor].principal, repo, "repoWriter"), assigned)
                self.assertIn((self.robots["a1"].principal, repo, expected), assigned)
            self.assertEqual([c.kwargs["permitted"] for c in check.call_args_list],
                             [False, True, True] * 2 + [False] * 4)
            self.assertEqual(result.get("parent_role"), expected if mode else None)
            self.assertEqual(result.get("parent_permissions"), sorted(probe._FILE_PERMISSIONS) if mode else None)

    def test_reopen_charge_and_resolve(self):
        rows = probe._publish_reports(self.folder, self.options, None, self.robots)
        self.assertEqual(self.client.attempts, 2)
        self.assertEqual(sum(r["size"] for r in rows.values()), probe._LIMIT)
        for actor, row in rows.items():
            args = self.folder, self.options, None, self.robots["a1"], row["handle_id"]
            with self.assertRaises(TypeError):
                probe.resolve(*args, pipeline=False)
            with self.assertRaises(probe.auth.Blocked):
                probe.resolve(*args, file_reader=None, pipeline=False)
            self.assertEqual(probe.resolve(*args, file_reader=False, pipeline=False)[1], probe._REPORTS[actor])
            self.client.files[row["repo"], row["commit"], row["path"]] = b"changed"
            with self.assertRaises(PachError):
                probe.resolve(*args, file_reader=False, pipeline=False)

    def test_recover_admission_from_private_bytes_and_independent_pin(self):
        folder = self.folder / self.client.project
        folder.mkdir(mode=0o700)
        record = probe._manifest(self.options)
        pin = _sha(probe._encode(record))
        probe.coexist._save(folder, "admission.json", record)
        rows = probe._publish_reports(folder, self.options, None, self.robots)
        restored = probe._restore(folder, pin, self.robots["a1"])
        self.assertEqual(restored, self.options)
        self.assertEqual(probe.resolve(folder, restored, None, self.robots["a1"],
                                       rows["a4"]["handle_id"], file_reader=False, pipeline=False)[1],
                         probe._REPORTS["a4"])
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, "0"*64, self.robots["a1"])
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, pin, self.robots["a6"])
        record["actors"]["a4"].append("extra")
        (folder / "admission.json").write_bytes(probe._encode(record))
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, _sha(probe._encode(record)), self.robots["a1"])

    def test_uncertain_write_never_reopens_as_new(self):
        self.client.lose_finish = True
        with self.assertRaises(PachError):
            probe._publish_reports(self.folder, self.options, None, self.robots)
        ledger = probe.ChildHandles(self.folder / "handles.db", **self.options)
        self.assertEqual(ledger.usage(), len(probe._REPORTS["a4"]))
        with self.assertRaisesRegex(probe.auth.Blocked, "unverified_reservation"):
            probe._publish(self.client, ledger, probe._identity(self.robots["a4"], "a4"), "a4",
                           probe._REPORTS["a4"], self.folder)
        self.assertEqual(self.client.attempts, 1)

    def test_denial_requires_both_interfaces_and_a_current_session(self):
        row = dict(repo="evidence-a4", path="/report.md", commit="b"*12+"4"+"a"*19, sha256="a"*64)
        with patch.object(probe.RobotCredentials, "_verify") as verify, \
                patch.object(probe.native_access, "_pfs", return_value="forbidden"), \
                patch.object(probe.native_access, "_s3", return_value="unavailable") as s3:
            with self.assertRaises(probe.auth.Blocked):
                probe._probe(None, self.robots["a6"], row, permitted=False)
            s3.return_value = "forbidden"
            probe._probe(None, self.robots["a6"], row, permitted=False)
            verify.side_effect = PachError("wrong principal")
            with self.assertRaises(PachError):
                probe._probe(None, self.robots["a6"], row, permitted=False)

    def test_never_adopt_existing_project_or_print_native_errors(self):
        args = ["--native", "--runtime", str(self.folder), "--project", self.client.project]
        (self.folder / self.client.project).mkdir()
        with patch.object(probe.native_pilot, "_admin") as admin, redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(args), 1)
            admin.assert_not_called()
            self.assertEqual(json.loads(out.getvalue())["reason"], "fresh_project_required")
        with patch.object(probe, "run", side_effect=PachError("secret")), redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(args), 1)
            self.assertNotIn("secret", out.getvalue())
