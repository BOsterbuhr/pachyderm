"""Exercise revision changes with real LivePach verification and a fake pilot."""

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import revision_probe as probe
from pach_harness.live_pach import LivePach, PachError, _encode, _sha

if __package__:
    from . import test_live_pach as fake
else:
    import test_live_pach as fake


PROJECT = "pam-tree-123456789a"
PIPELINE = dict(name="review-notes", project=dict(name=PROJECT))
SPEC1, SPEC2 = fake.SPEC, "c" * 32
FIRST, SECOND = f"{1:032x}", f"{2:032x}"
ADMIN = "a" * 32


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.directory = self.root / PROJECT
        self.cli = self.root / "bin/pachctl"
        self.enterContext(patch.object(fake, "PROJECT", PROJECT))
        self.enterContext(patch.object(fake, "PIPELINE", PIPELINE))
        self.cluster = fake.Cluster()
        self.fault = None
        self.stopped = self.updated = False
        self.profiles = {}
        self.removed, self.revoked, self.actions = [], [], []
        self.enterContext(patch.object(probe.native_pilot, "_admin", return_value=(self.cli, "d" * 32, ADMIN)))
        self.enterContext(patch.object(probe.native_pilot, "robot", self.robot))
        self.enterContext(patch.object(probe.auth, "_read", self.read))
        self.enterContext(patch.object(probe.native_dispatch, "_read", self.read))
        self.enterContext(patch.object(probe.observer_mutation, "_write", self.denial))
        self.enterContext(patch.object(probe.time, "sleep"))
        self.enterContext(patch.object(LivePach, "probe", return_value="2.12.2"))
        self.enterContext(patch.object(LivePach, "_cmd", lambda client, *a, **kw: self.cmd(client, *a, **kw)))

    @contextmanager
    def robot(self, cli, admin):
        self.assertEqual((cli, admin), (self.cli, ADMIN))
        token = str(len(self.profiles) + 1) * 32
        self.profiles[token] = "robot:pam-check-test-" + token[0]
        try:
            yield self.profiles[token], token
        finally:
            self.revoked.append(token)

    def read(self, cli, *args, token=None):
        self.assertEqual(str(cli), str(self.cli))
        if args[0] == "version":
            return (fake.VERSION * 2).decode()
        if args == ("list", "project", "--raw"):
            names = ["default", PROJECT] if self.fault == "existing" else ["default"]
            return "".join(json.dumps(dict(project=dict(name=n))) for n in names)
        self.assertIn(PROJECT, args)
        if args[0] == "auth" and args[1] == "get":
            owner = self.profiles["1" * 32]
            if args[2] == "project":
                return f"{owner}: [projectWriter]\npach:root: [projectOwner]\n"
            role = "repoReader" if args[3] == "tasks" else "repoWriter"
            return f"{owner}: [repoOwner]\npipeline:{PROJECT}/review-notes: [{role}]\n"
        self.assertEqual(token, ADMIN)
        self.actions.append(args)
        if args[:2] == ("auth", "set"):
            if args[4] == "none":
                self.removed.append(args[5])
            return ""
        if args == ("list", "repo", "--project", PROJECT, "--raw"):
            return "".join(json.dumps(dict(repo=fake.ref(repo, "")["repo"]))
                           for repo in ("tasks", "review-notes"))
        if args == ("list", "pipeline", "--project", PROJECT, "--raw"):
            if self.cluster.spec is None:
                return ""
            return json.dumps(dict(pipeline=PIPELINE, version="2" if self.updated else "1",
                                   stopped=self.stopped, state="PIPELINE_PAUSED" if self.stopped else "RUNNING"))
        if args[0] == "stop":
            self.assertEqual(args, ("stop", "pipeline", "review-notes", "--project", PROJECT))
            if self.fault == "stop":
                raise TimeoutError(ADMIN)
            self.stopped = True
            return ""
        self.assertEqual(args, ("create", "project", PROJECT))
        if self.fault == "collision":
            raise TimeoutError(ADMIN)
        return ""

    def denial(self, cli, deployment, token, project, *args, body):
        self.assertEqual((deployment, token, project, args), ("d"*32, "2"*32, PROJECT, probe._UPDATE))
        self.assertEqual(json.loads(body), dict(self.cluster.spec, description=probe._DESCRIPTION))
        expected = probe.native_access._denial(self.profiles[token], dict(project=project, repo="review-notes"),
                                               "REPO_WRITE")
        if self.fault == "generic":
            expected = "Permission denied"
        text = "error: could not create pipeline: rpc error: code = PermissionDenied desc = " + expected
        return subprocess.CompletedProcess(args, 1, b"", (text + "\n").encode())

    def cmd(self, client, *args, data=b""):
        who = client._credentials.session_token[0]
        op = args[:2]
        if op == ("inspect", "project"):
            info = dict(roles=["projectWriter"], permissions=["PROJECT_CREATE_REPO"]) if who == "1" else {}
            return _encode(dict(project=dict(name=PROJECT), auth_info=info))
        if op == ("inspect", "repo"):
            perms = sorted(probe.auth._READER)
            if self.fault == "excess":
                perms.append("REPO_WRITE")
            return _encode(dict(repo=fake.ref(args[2], "")["repo"],
                                auth_info=dict(roles=["repoReader"], permissions=perms)))
        if op == ("inspect", "pipeline"):
            historical = args[2] == "review-notes^"
            self.assertFalse(historical and not self.updated)
            info = json.loads(self.cluster(*args))
            if self.updated and not historical:
                info.update(version="2", spec_commit=fake.ref("review-notes", SPEC2, "spec"),
                            effective_spec_json=json.dumps(self.upgrade), stopped=self.stopped)
            if historical and self.fault == "history":
                info["effective_spec_json"] = json.dumps(self.upgrade)
            return _encode(info)
        if op == ("update", "pipeline"):
            self.assertEqual(who, "1")
            self.assertFalse(self.updated)
            self.assertEqual(self.cluster.count, 1)
            self.upgrade = json.loads(data)
            self.assertEqual(self.upgrade, dict(self.cluster.spec, description=probe._DESCRIPTION))
            if "--dry-run" in args:
                return _encode(dict(self.upgrade, update=self.fault != "dry"))
            self.updated = True
            if self.fault == "lost_update":
                raise TimeoutError(ADMIN)
            self.cluster.files["review-notes@" + SPEC2] = self.cluster.files["tasks@" + FIRST]
            return b""
        if op == ("list", "job"):
            ids = [FIRST, SECOND, SPEC1, SPEC2]
            if self.fault == "extra":
                ids.append("b" * 32)
            return b"".join(_encode(dict(job=dict(id=cid, pipeline=PIPELINE),
                pipeline_version="1" if cid in (FIRST, SPEC1) else "2", state="JOB_SUCCESS",
                data_total="0" if cid == SPEC1 else "1", data_processed="0" if cid == SPEC1 else "1"))
                for cid in ids)
        if op == ("wait", "job"):
            info = json.loads(self.cluster(*args))
            if info["job"]["id"] != FIRST:
                info["pipeline_version"] = "2" if self.fault != "old" else "1"
                if self.fault == "skipped":
                    info["data_skipped"] = "1"
            return _encode(info)
        if op == ("wait", "commit") and args[2].startswith("review-notes@"):
            info = json.loads(self.cluster(*args))
            cid = info["commit"]["id"]
            if cid in (SECOND, SPEC2):
                info["direct_provenance"] = [fake.ref("review-notes", SPEC2, "spec"),
                                             fake.ref("tasks", SECOND if cid == SECOND else FIRST)]
            if self.fault == "provenance" and who == "3" and cid == FIRST:
                info["direct_provenance"][0]["id"] = SPEC2
            return _encode(info)
        if op == ("get", "file") and self.fault == "digest" and self.updated and FIRST in args[2]:
            return b"changed"
        if who != "1":
            self.assertIn(args[0], ("wait", "list", "get", "inspect"))
        return self.cluster(*args, data=data)

    def test_completed_v1_reverified_through_stopped_v2(self):
        report = probe.run(self.root, PROJECT)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report, json.loads((self.directory / "revision-probe.json").read_bytes()))
        self.assertEqual((self.directory / "native-tree.json").read_bytes(),
                         _encode(dict(project=PROJECT, schema=1)))
        self.assertEqual([row["spec_commit"] for row in report["jobs"]], [SPEC1, SPEC2])
        self.assertEqual([row["job"] for row in report["jobs"]], [FIRST, SECOND])
        self.assertEqual(report["upgrade_job"]["input_commit"], FIRST)
        self.assertEqual(report["upgrade_job"]["sha256"], report["jobs"][0]["sha256"])
        for version, row in enumerate(report["jobs"], 1):
            self.assertEqual(row["sha256"], _sha(_encode(dict(schema=1, project=PROJECT, revision=version))))
        self.assertTrue(self.stopped)
        self.assertEqual(self.revoked, ["2"*32, "1"*32, "3"*32])
        self.assertEqual(self.removed.count(self.profiles["1"*32]), 3)
        self.assertTrue(all(token not in json.dumps(report) for token in self.profiles))

    def test_no_provision_or_cleanup_on_reused_project(self):
        for self.fault in ("existing", "collision"):
            with self.assertRaises((probe.auth.Blocked, TimeoutError)):
                probe.run(self.root, PROJECT)
        for project in (PROJECT, "default", "pam-tree-zzz", "pam-tree-123456789a/.."):
            with self.assertRaises(probe.auth.Blocked):
                probe.run(self.root, project)
        self.assertEqual(self.actions, [("create", "project", PROJECT)])
        self.assertFalse((self.directory / "native-tree.json").exists())

    def test_permanent_failure_still_cleans_up_writer(self):
        self.fault = "lost_update"
        with self.assertRaises(TimeoutError):
            probe.run(self.root, PROJECT)
        self.assertTrue(self.updated and self.stopped)
        self.assertEqual(self.cluster.count, 1)
        self.assertEqual(self.removed.count(self.profiles["1"*32]), 3)
        self.assertFalse((self.directory / "revision-probe.json").exists())

    def test_deadline_still_revokes_temporary_writer(self):
        with patch.object(probe.time, "monotonic", side_effect=[0, 721]):
            with self.assertRaisesRegex(probe.auth.Blocked, "probe_window_expired"):
                probe.run(self.root, PROJECT)
        self.assertEqual(self.revoked, ["1"*32])
        self.assertFalse(self.updated or self.cluster.commands)

    def test_stop_failure_never_reports_verification_or_private_error(self):
        self.fault = "stop"
        prior = os.umask(0o077)
        self.addCleanup(os.umask, prior)
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(probe.main(["--native", "--runtime", str(self.root), "--project", PROJECT]), 1)
        self.assertNotIn(ADMIN, stdout.getvalue())
        self.assertEqual(self.removed.count(self.profiles["1"*32]), 3)
        self.assertEqual(self.revoked, ["2"*32, "1"*32])
        self.assertFalse((self.directory / "revision-probe.json").exists())


def failure_case(fault):
    def check(self):
        self.fault = fault
        with self.assertRaises((probe.auth.Blocked, PachError)):
            probe.run(self.root, PROJECT)
        self.assertTrue(self.stopped)
        self.assertFalse((self.directory / "revision-probe.json").exists())
        if fault in ("excess", "generic", "dry"):
            self.assertFalse(self.updated)
    return check


for fault in ("excess", "generic", "dry", "old", "history", "skipped", "digest", "provenance", "extra"):
    setattr(UpgradeTests, f"test_reject_{fault}", failure_case(fault))
