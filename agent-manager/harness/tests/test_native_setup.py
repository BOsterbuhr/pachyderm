"""Offline simulation of a single disposable pilot. No binaries run."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import native_setup as setup


class NativeSetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ".runtime"
        self.native = self.root / "native"
        for directory in (self.root, self.root / "kube", self.root / "bin"):
            directory.mkdir(mode=0o700)
        for name in ("kube/config", "bin/kubectl", "bin/pachctl"):
            (self.root / name).touch(mode=0o600 if name == "kube/config" else 0o700)
        self.args = ["--runtime", str(self.root), "--activate"]
        self.pin = dict(id="b" * 32, deployment_id="Z0" * 16)
        self.expected = dict(self.pin, namespace=setup.SCOPE)
        self.token = "a1" * 16  # Synthetic sentinel for leakage checks.
        self.env = dict(WORKER_IMAGE="docker.io/pachyderm/worker:2.12.2",
                        WORKER_SIDECAR_IMAGE=setup._PACHD, STORAGE_BACKEND="LOCAL",
                        STORAGE_HOST_PATH="/var/pam-e237-pilot/pachd")
        self.annotations = {"meta.helm.sh/release-name": setup.SCOPE,
                            "meta.helm.sh/release-namespace": setup.SCOPE}
        self.api = "https://kubernetes.docker.internal:6443"
        self.responses = {
            ("version", "--raw", "--timeout", "5s"): json.dumps(dict(major=2, minor=12, micro=2)) * 2,
            ("list", "project", "--raw"): '{"project":{"name":"default"}}',
            ("list", "repo", "--all-projects", "--raw"): "",
            ("list", "pipeline", "--all-projects", "--raw"): "",
            ("list", "job", "--all-projects", "--expand", "--history", "all", "--raw"): "",
        }
        self.acl = {("cluster",): ("allClusterUsers: [projectCreator]\npach:root: [clusterAdmin]\n"
                                  "internal:auth-server: [clusterAdmin]\n"),
                    ("project", "default"): "allClusterUsers: [projectWriter]\n"}
        self.active = False
        self.after_activation = None
        self.lost_reply = False
        self.ignore_removal = False
        self.anonymous = b"error: the auth service is not activated\n"
        self.root_identity = 'You are "pach:root"\n'
        self.changes = []
        self.enterContext(patch.object(setup.secrets, "token_hex", return_value=self.token))
        self.run_cli = self.enterContext(patch.object(subprocess, "run", side_effect=self.simulate))

    def _kube(self, args):
        if args == ("config", "view", "--minify", "-o", "json"):
            return json.dumps({"current-context": "docker-desktop", "clusters": [
                dict(name="docker-desktop", cluster={"server": self.api, "certificate-authority-data": "DATA+OMITTED"})]}).encode()
        if args == ("get", "deployment/pachd", "-o", "json"):
            container = dict(name="pachd", image=setup._PACHD,
                             env=[dict(name=k, value=v) for k, v in self.env.items()])
            pod = dict(containers=[container], nodeSelector={"kubernetes.io/hostname": "desktop-worker"})
            return json.dumps(dict(metadata=dict(name="pachd", namespace=setup.SCOPE,
                                                 annotations=self.annotations),
                                   status=dict(readyReplicas=1),
                                   spec=dict(replicas=1, template=dict(spec=pod)))).encode()
        self.assertEqual(args, ("get", "secret/pachyderm-deployment-id-secret", "-o",
                                "jsonpath={.data.CLUSTER_DEPLOYMENT_ID}"))
        return base64.b64encode(self.expected["deployment_id"].encode())

    def simulate(self, cmd, **options):
        env = options["env"]
        self.assertNotIn(self.token, str((cmd, env)))
        self.assertEqual(env["HOME"], options["cwd"])
        if cmd[0] == str(self.root / "bin/kubectl"):
            self.assertEqual(set(env), {"HOME"})
            self.assertEqual(cmd[1:7], ["--kubeconfig", str(self.root / "kube/config"),
                                       "--context", "docker-desktop", "-n", setup.SCOPE])
            return subprocess.CompletedProcess(cmd, 0, self._kube(tuple(cmd[7:])), b"")
        self.assertEqual(cmd[:2], [str(self.root / "bin/pachctl"), "--no-color"])
        self.assertLessEqual(set(env), {"HOME", "PACH_CONFIG", "TMPDIR"})
        config = Path(env["PACH_CONFIG"])
        self.assertEqual(config.parent, Path(options["cwd"]))
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        v2 = json.loads(config.read_text())["v2"]
        self.assertEqual(v2["active_context"], "pam")
        self.assertEqual(set(v2["contexts"]), {"pam"})
        context = v2["contexts"]["pam"]
        self.assertEqual(context["pachd_address"], "grpc://127.0.0.1:30650")
        token = context.get("session_token")
        args = tuple(cmd[2:])
        if args == ("auth", "activate", "--only-activate", "--supply-root-token"):
            self.assertIsNone(token)
            self.assertEqual(context["cluster_deployment_id"], self.expected["deployment_id"])
            self.assertEqual(options["input"], (self.token + "\n").encode())
            self.assertEqual((options["stdout"], options["stderr"]), (subprocess.DEVNULL,) * 2)
            self.assertEqual(stat.S_IMODE(self.native.stat().st_mode), 0o700)
            for name in ("admin.json", "cluster.json"):
                self.assertEqual(stat.S_IMODE((self.native / name).stat().st_mode), 0o600)
            self.assertEqual(setup._private(self.native / "cluster.json"), self.expected)
            self.assertEqual(setup._private(self.native / "admin.json"),
                             setup._config(self.expected["deployment_id"], self.token))
            self.changes.append(args)
            self.active = True
            if self.after_activation:
                self.after_activation()
            config.write_text(self.token)
            if self.lost_reply:
                raise subprocess.TimeoutExpired(cmd, 90, output=self.token)
            return subprocess.CompletedProcess(cmd, 0)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        if args == ("auth", "whoami") and token is None:
            denial = b"error: no authentication token (try logging in)\n"
            return subprocess.CompletedProcess(cmd, 1, b"", denial if self.active else self.anonymous)
        if args == ("inspect", "cluster", "--raw"):
            self.assertIsNone(token)
            output = json.dumps(self.pin)
        elif args[0] == "auth":
            self.assertTrue(self.active)
            self.assertEqual(token, self.token)
            if args == ("auth", "whoami"):
                output = self.root_identity
            elif args[1] == "get":
                output = self.acl[args[2:]]
            else:
                self.assertEqual(args[1], "set")
                self.assertEqual(args[-2:], ("none", "allClusterUsers"))
                self.changes.append(args)
                key = args[2:-2]
                if not self.ignore_removal:
                    self.acl[key] = self.acl[key].split("\n", 1)[1]
                output = ""
        else:
            self.assertIsNone(token)
            output = self.responses[args]
        return subprocess.CompletedProcess(cmd, 0, output.encode(), self.token.encode())

    def invoke(self, expected):
        log = StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            self.assertEqual(setup.main(self.args), expected)
        self.assertNotIn(self.token, log.getvalue())
        self.assertNotIn(self.expected["deployment_id"], log.getvalue())
        self.assertEqual("verified" in log.getvalue(), expected == 0)

    def test_fresh_activation_and_exact_grants(self):
        self.invoke(0)
        self.assertEqual(self.changes, [
            ("auth", "activate", "--only-activate", "--supply-root-token"),
            ("auth", "set", "cluster", "none", "allClusterUsers"),
            ("auth", "set", "project", "default", "none", "allClusterUsers")])
        self.assertEqual(self.acl[("project", "default")], "")
        for call in self.run_cli.call_args_list:
            self.assertFalse(Path(call.kwargs["cwd"]).exists())

    def test_requires_explicit_switch_and_never_echoes_invalid_options(self):
        for flag in ([], ["--activate", "--token", self.token]):
            log = StringIO()
            with redirect_stderr(log), self.assertRaises(SystemExit):
                setup.main(self.args[:2] + flag)
            self.assertNotIn(self.token, log.getvalue())
        self.run_cli.assert_not_called()

    def test_existing_directory_dangling_link_or_insecure_runtime(self):
        self.native.mkdir(mode=0o700)
        self.invoke(1)
        self.native.rmdir()
        self.native.symlink_to(self.root / "missing")
        self.invoke(1)
        self.native.unlink()
        (self.root / "kube/config").chmod(0o644)
        self.invoke(1)
        (self.root / "kube/config").chmod(0o600)
        self.root.chmod(0o755)
        self.invoke(1)
        self.run_cli.assert_not_called()

    def test_active_or_ambiguous_auth_never_activates(self):
        for msg in (b"error: no authentication token (try logging in)\n", b"unavailable", b""):
            self.anonymous = msg
            self.invoke(1)
        self.assertFalse(self.native.exists())
        self.assertFalse(self.changes)

    def test_foreign_release_deployment_or_version(self):
        for target, key, value in (
            (self.annotations, "meta.helm.sh/release-namespace", "other"),
            (self.annotations, "meta.helm.sh/release-name", "other"),
            (self.env, "WORKER_IMAGE", "other"),
            (self.env, "STORAGE_BACKEND", "S3"),
            (self.pin, "deployment_id", "q" * 32),
            (self.pin, "paused", True),
            (self.pin, "pending_restart", True),
            (self.responses, ("version", "--raw", "--timeout", "5s"),
             json.dumps(dict(major=2, minor=12, micro=1)) * 2),
        ):
            with self.subTest(key=key), patch.dict(target, {key: value}):
                self.invoke(1)
        self.api = "https://other.example:6443"
        self.invoke(1)
        self.assertFalse(self.native.exists())
        self.assertFalse(self.changes)

    def test_only_stopped_pilot_work_and_terminal_historical_jobs(self):
        project = dict(name="pam-d-123456789a")
        pipeline = dict(project=project, name="review-notes")
        projects, repos, pipelines, jobs = [k for k in self.responses if k[0] == "list"]
        self.responses[projects] += json.dumps(dict(project=project))
        self.responses[repos] = json.dumps(dict(repo=dict(project=project, name="tasks", type="user")))
        self.responses[pipelines] = json.dumps(dict(pipeline=pipeline, state="PIPELINE_PAUSED", stopped=True))
        self.responses[jobs] = json.dumps(dict(job=dict(pipeline=pipeline), state="JOB_SUCCESS"))
        for key, extra in (
            (projects, '{"project":{"name":"other"}}'),
            (projects, '{"project":{"name":"pam-d-123456789a","name":"default"}}'),
            (repos, '{"repo":{"project":{"name":"default"},"name":"tasks","type":"user"}}'),
            (pipelines, json.dumps(dict(pipeline=pipeline, stopped=False, state="PIPELINE_RUNNING"))),
            (jobs, json.dumps(dict(job=dict(pipeline=pipeline), state="JOB_RUNNING"))),
            (jobs, "unparseable"),
        ):
            with self.subTest(key=key), patch.dict(self.responses, {key: self.responses[key] + extra}):
                self.invoke(1)
        self.assertFalse(self.native.exists())
        self.assertFalse(self.changes)
        self.invoke(0)

    def test_desktop_kind_uses_a_dynamic_loopback_port(self):
        for bad in ("127.0.0.1:65536", "127.0.0.1:1023", "127.0.0.1:58012/other", "0.0.0.0:58012"):
            self.api = "https://" + bad
            self.invoke(1)
        self.assertFalse(self.changes)
        self.api = "https://127.0.0.1:58012"
        self.invoke(0)

    def test_failed_persistence_blocks_activation(self):
        with patch.object(setup.os, "fsync", side_effect=OSError(self.token)):
            self.invoke(1)
        self.assertFalse(self.changes)

    def test_lost_reply_keeps_private_recovery_files_and_prevents_retry(self):
        self.lost_reply = True
        self.invoke(1)
        before = self.run_cli.call_count
        self.invoke(1)
        self.assertEqual(self.run_cli.call_count, before)
        self.assertEqual(len(self.changes), 1)
        self.assertEqual(setup._private(self.native / "cluster.json"), self.expected)
        self.assertEqual(setup._private(self.native / "admin.json"),
                         setup._config(self.expected["deployment_id"], self.token))

    def test_foreign_forward_after_activation_never_receives_admin_session(self):
        self.after_activation = lambda: self.pin.update(id="f" * 32)
        self.invoke(1)
        self.assertEqual(len(self.changes), 1)
        self.assertEqual(self.run_cli.call_args.args[0][-3:], ["inspect", "cluster", "--raw"])

    def test_no_proof_of_anonymous_rejection_blocks_grant_changes(self):
        self.after_activation = lambda: setattr(self, "active", False)
        self.invoke(1)
        self.assertEqual(len(self.changes), 1)

    def test_wrong_admin_blocks_all_acl_changes(self):
        self.root_identity = 'You are "robot:other"\n'
        self.invoke(1)
        self.assertEqual(len(self.changes), 1)

    def test_unexpected_second_default_prevents_both_acl_writes(self):
        self.acl[("project", "default")] = "allClusterUsers: [projectOwner projectWriter]\n"
        self.invoke(1)
        self.assertEqual(len(self.changes), 1)

    def test_readback_verifies_removal(self):
        self.ignore_removal = True
        self.invoke(1)
        self.assertEqual(len(self.changes), 3)
