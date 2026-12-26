"""Exercise the real host command builder with a simulated 2.12.2 CLI."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from functools import partial
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness.dispatch_pach import RegistrationPach
from pach_harness.live_pach import LivePach, PachError, RobotCredentials
from pach_harness.pilot import TRANSFORM
from pach_harness.reconcile import Observer, main, save_binding

if __package__:
    from .test_live_pach import Cluster, ENDPOINT, PROJECT, SPEC, VERSION
else:
    from test_live_pach import Cluster, ENDPOINT, PROJECT, SPEC, VERSION


ROBOT = dict(project=PROJECT, deployment_id="D" * 32, principal="robot:pam-review",
             session_token="ab" * 16)


def whoami(minutes=30, principal=ROBOT["principal"]):
    expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return f'You are "{principal}"\nsession expires: {expires:%d %b %y %H:%M UTC}\n'.encode()


class RobotTransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.creds = self.root / "session.json"
        self.creds.touch(mode=0o600)
        self.creds.write_text(json.dumps(ROBOT))
        self.cli = self.root / "bin/pachctl"
        self.robot = RobotCredentials.from_file(self.creds)
        self.options = dict(project=PROJECT, node="desktop-worker", credentials=self.robot,
                            pachctl=self.cli)
        self.host = LivePach(ENDPOINT, image=TRANSFORM, **self.options)
        self.fixture = Cluster()
        self.stopped = False
        self.revision = SPEC
        self.version = VERSION * 2
        self.anonymous = b"error: no authentication token (try logging in)\n"
        self.cluster = {"deployment_id": ROBOT["deployment_id"]}
        self.identity = whoami()
        self.project = {"project": {"name": PROJECT}, "auth_info": {
            "roles": ["projectOwner"], "permissions": ["PROJECT_CREATE_REPO"]}}
        self.commands = []
        self.homes = set()
        self.enterContext(patch("subprocess.run", side_effect=self.invoke))

    def tearDown(self):
        self.assertFalse(any(path.exists() for path in self.homes))

    def invoke(self, cmd, *, env, cwd, capture_output, timeout, **opts):
        self.assertEqual(cmd[:2], [str(self.cli), "--no-color"])
        self.assertEqual(set(env), {"HOME", "PACH_CONFIG"})
        self.assertEqual(env["HOME"], cwd)
        path = Path(env["PACH_CONFIG"])
        self.assertEqual(path.parent, Path(cwd))
        self.assertNotIn(path, self.homes)
        self.homes.add(path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(capture_output and timeout > 0)
        self.assertNotIn(ROBOT["session_token"], repr((cmd, env, opts)))
        cfg = json.loads(path.read_text())["v2"]
        self.assertFalse(cfg["metrics"])
        self.assertEqual(cfg["active_context"], "pam")
        self.assertEqual(set(cfg["contexts"]), {"pam"})
        context = cfg["contexts"]["pam"]
        self.assertEqual(context["pachd_address"], ENDPOINT)
        args = tuple(cmd[2:])
        if args == ("version", "--raw", "--timeout", "5s"):
            self.assertNotIn("session_token", context)
            self.commands.append("version")
            result = self.version
        elif args == ("auth", "whoami") and "session_token" not in context:
            self.commands.append("anonymous")
            return subprocess.CompletedProcess(cmd, 1, b"", self.anonymous)
        elif args == ("inspect", "cluster", "--raw"):
            self.assertNotIn("session_token", context)
            self.commands.append("cluster")
            result = json.dumps(self.cluster).encode()
        elif args == ("auth", "whoami"):
            self.commands.append("identity")
            self.assertEqual(context["session_token"], ROBOT["session_token"])
            if self.identity is None:
                return subprocess.CompletedProcess(cmd, 1, b"", ROBOT["session_token"].encode())
            result = self.identity
        else:
            self.assertEqual(self.commands[-4:], ["version", "anonymous", "cluster", "identity"])
            self.assertEqual(context, dict(pachd_address=ENDPOINT, project=PROJECT,
                                           cluster_deployment_id=ROBOT["deployment_id"],
                                           session_token=ROBOT["session_token"]))
            self.assertTrue(opts["check"])
            if args[:2] in (("inspect", "project"), ("create", "project")):
                self.assertEqual(args[2], PROJECT)
            else:
                self.assertEqual(args[-2:], ("--project", PROJECT))
                args = args[:-2]
            self.commands.append(args[:2])
            if args == ("inspect", "project", PROJECT, "--raw"):
                result = json.dumps(self.project).encode()
            elif args[:2] == ("inspect", "commit"):
                result = self.fixture("wait", "commit", args[2], "--raw")
            else:
                result = self.fixture(*args, data=opts["input"])
                if args[:2] == ("inspect", "pipeline"):
                    info = json.loads(result)
                    info["stopped"] = self.stopped
                    info["spec_commit"]["id"] = self.revision
                    result = json.dumps(info).encode()
        return subprocess.CompletedProcess(cmd, 0, result, b"")

    def test_private_file_and_fixed_scope(self):
        self.assertNotIn(ROBOT["session_token"], repr(self.robot))
        for changes in ({"principal": "pach:root"}, {"principal": "robot:other"},
                        {"deployment_id": ""}, {"session_token": ""}, {"project": "default"}):
            with self.assertRaises(PachError):
                RobotCredentials(**(ROBOT | changes))
        for changes in ({"project": "pam-other"}, {"pachctl": "pachctl"}, {"credentials": ROBOT}):
            with self.assertRaises(PachError):
                LivePach(ENDPOINT, image=TRANSFORM, **(self.options | changes))
        with self.assertRaises(PachError):
            LivePach("grpc://127.0.0.1:1234", image=TRANSFORM, **self.options)
        for raw in (json.dumps(ROBOT | {"untrusted": True}), '{"project": "dup",' + json.dumps(ROBOT)[1:],
                    "x" * 4097, "{}"):
            self.creds.write_text(raw)
            with self.assertRaises(PachError):
                RobotCredentials.from_file(self.creds)
        self.creds.write_text(json.dumps(ROBOT))
        self.creds.chmod(0o644)
        with self.assertRaises(PachError):
            RobotCredentials.from_file(self.creds)
        self.creds.chmod(0o600)
        link = self.root / "link"
        link.symlink_to(self.creds)
        with self.assertRaises(PachError):
            RobotCredentials.from_file(link)
        self.assertFalse(self.commands)

    def test_verify_cluster_before_sending_session(self):
        for field, value in (("version", VERSION + b"{}"), ("anonymous", b"error: the auth service is not activated\n"),
                             ("anonymous", b"unexpected"), ("cluster", {"deployment_id": "x" * 32}),
                             ("cluster", self.cluster | {"paused": True}),
                             ("cluster", self.cluster | {"pending_restart": True})):
            with patch.object(self, field, value), self.assertRaises(PachError):
                self.host.provision()
            self.assertNotIn("identity", self.commands)
            self.assertFalse(self.fixture.commands)

    def test_no_credential_publication_or_project_override(self):
        self.host.provision()
        self.commands.clear()
        with self.assertRaises(PachError):
            self.host.put_evidence("a2", ROBOT["session_token"].encode())
        with self.assertRaises(PachError):
            self.host.publish({"summary": ROBOT["session_token"]})
        with self.assertRaises(PachError):
            self.host._cmd("create", "project", "pam-other")
        with self.assertRaises(PachError):
            self.host._cmd("inspect", "pipeline", "review-notes", "--project=pam-other")
        self.assertFalse(self.commands)

    def test_session_must_still_be_valid_before_every_operation(self):
        self.assertEqual(self.host.probe(), "2.12.2")
        for response in (whoami(-1), whoami(1500), whoami(principal="pach:root"),
                         whoami(principal="robot:pam-other"), whoami() * 2, None,
                         b'You are "robot:pam-review"\n'):
            self.identity = response
            with self.assertRaises(PachError) as error:
                self.host._cmd("create", "project", PROJECT)
            self.assertNotIn(ROBOT["session_token"], str(error.exception))
        self.assertFalse(self.fixture.commands)

    def test_registration_supplies_session_only_to_cli(self):
        manager = Mock(return_value={"state": "bound"})
        host = RegistrationPach(manager=manager, **self.options)
        host.provision(existing_project=True)
        self.assertIn(("inspect", "project"), self.commands)
        self.assertNotIn(("create", "project"), self.commands)
        saved = Mock()
        host.submit(b"synthetic", saved)
        self.assertNotIn(ROBOT["session_token"], repr((self.fixture.spec, self.fixture.files,
                                                      manager.call_args_list, saved.call_args_list)))

    def test_prepared_project_requires_matching_native_scope(self):
        for override in ({"project": {"name": "pam-other"}}, {"auth_info": {}},
                         {"auth_info": self.project["auth_info"] | {"roles": ["clusterAdmin"]}}):
            with patch.dict(self.project, override), self.assertRaises(PachError):
                self.host.provision(existing_project=True)
        self.assertFalse(self.fixture.commands)

    def test_stopped_reconciliation_is_read_only_and_pinned(self):
        case = self.root / PROJECT
        case.mkdir()
        self.host.provision()
        self.host.before_upload = partial(save_binding, case, "case", 1, "a2")
        report = self.host.put_evidence("a2", b"short report")
        self.host.before_upload = partial(save_binding, case, "case", 2, "a2")
        commit = self.host.publish(dict(schema=1, actor="a2", turn=2, run_id="case",
                                        source_commit=report["commit"], repo=report["repo"],
                                        sha256=report["sha256"], words=2, lines=1))
        self.stopped = True
        with self.assertRaises(PachError):
            self.host.publish({"id": 2})
        self.commands.clear()
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--runtime", str(self.root), "--project", PROJECT, "--credentials", str(self.creds)])
        self.assertEqual(json.loads(output.getvalue())["verified_jobs"], [commit])
        self.assertNotIn(ROBOT["session_token"], output.getvalue())
        observer = Observer(ENDPOINT, image=TRANSFORM, **self.options)
        self.revision = "e" * 32
        with self.assertRaises(PachError):
            observer.reconcile(case)
        self.assertTrue(all(op[0] in ("wait", "get", "list", "inspect") for op in self.commands
                            if isinstance(op, tuple)))
        self.commands.clear()
        for cmd in (("put", "file", "task"), ("start", "pipeline", "review-notes"),
                    ("get", "file", "tasks@master:/task.json"),
                    ("get", "file", f"tasks@{commit}:/task.json", "--output", "other")):
            with self.assertRaises(PachError):
                observer._cmd(*cmd)
        self.assertFalse(self.commands)

    def test_reconcile_parser_redacts_mistaken_secret_flags(self):
        output = io.StringIO()
        with redirect_stderr(output), self.assertRaises(SystemExit):
            main(["--runtime", str(self.root), "--project", PROJECT, "--token", "sentinel"])
        self.assertNotIn("sentinel", output.getvalue())
        self.assertFalse(self.commands)
