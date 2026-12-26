"""Synthetic cold-restore readback. No binaries, services or real credentials."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import restore_verify as restore


CONTENT = b"synthetic recovery report"
TOKEN = "c" * 32
SOURCE, COPY = "A" * 32, "B" * 32
PROJECT, REPO = "pam-live-03", "evidence-a4"
COMMIT = "1" * 12 + "4" + "1" * 19
REF = REPO + "@" + COMMIT
ROBOT = dict(project=PROJECT, principal="robot:pam-restore", deployment_id=COPY, session_token=TOKEN)
RECORD = dict(source_deployment_id=SOURCE, inventory_sha256="d" * 64, project=PROJECT, repo=REPO,
              commit=COMMIT, path="/report.md", size=len(CONTENT), sha256=hashlib.sha256(CONTENT).hexdigest())
IDENTITY = dict(id=COMMIT, repo=dict(project={"name": PROJECT}, name=REPO, type="user"))
VERSION = b'{"major":2,"minor":12,"micro":2}'
ANON = b"error: no authentication token (try logging in)\n"


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "bin/pachctl"
        self.cli.parent.mkdir(mode=0o700)
        self.cli.touch(mode=0o700)
        self.pin = self.root / "pin.json"
        self.manifest = self.root / "source.json"
        self.robot = self.root / "reader.json"
        for path in (self.pin, self.manifest, self.robot):
            path.touch(mode=0o600)
        self.robot.write_text(json.dumps(ROBOT))
        self.files()
        self.anonymous = ANON
        self.deployments = [COPY] * 3
        self.calls = []
        self.homes = []
        self.commit = dict(commit=IDENTITY, finished="2026-01-01T00:00:00Z")
        self.entry = dict(file=dict(commit=IDENTITY, path="/report.md"),
                          file_type="FILE", size_bytes=str(len(CONTENT)))
        self.extra = b""
        self.body = CONTENT
        self.enterContext(patch.object(subprocess, "run", side_effect=self.execute))

    def files(self, record=RECORD, **override):
        payload = record if isinstance(record, bytes) else json.dumps(record).encode()
        self.manifest.write_bytes(payload)
        pin = dict(source_deployment_id=SOURCE, restored_deployment_id=COPY, principal=ROBOT["principal"],
                   project=PROJECT, repo=REPO, manifest_sha256=hashlib.sha256(payload).hexdigest())
        self.pin.write_text(json.dumps(pin | override))

    def execute(self, cmd, *, env, cwd, **kwargs):
        self.assertEqual(cmd[:2], [str(self.cli), "--no-color"])
        self.assertNotIn(TOKEN, " ".join(cmd))
        self.assertEqual(set(env), {"HOME", "PACH_CONFIG"})
        self.assertEqual(env["HOME"], cwd)
        self.homes.append(Path(cwd))
        config = json.loads(Path(env["PACH_CONFIG"]).read_bytes())["v2"]
        self.assertFalse(config["metrics"])
        ctx = config["contexts"][config["active_context"]]
        self.assertEqual(ctx["pachd_address"], "grpc://127.0.0.1:30650")
        token = ctx.get("session_token")
        args = tuple(cmd[2:])
        self.calls.append((args, bool(token)))

        def ok(data):
            return subprocess.CompletedProcess(cmd, 0, data, b"")

        if args == ("version", "--raw", "--timeout", "5s"):
            self.assertIsNone(token)
            return ok(VERSION * 2)
        if args == ("inspect", "cluster", "--raw"):
            self.assertIsNone(token)
            return ok(json.dumps({"deployment_id": self.deployments.pop(0)}).encode())
        if args == ("auth", "whoami"):
            if token is None:
                return subprocess.CompletedProcess(cmd, 1, b"", self.anonymous)
            self.assertEqual(token, TOKEN)
            stamp = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%d %b %y %H:%M UTC")
            return ok(f'You are "robot:pam-restore"\nsession expires: {stamp}\n'.encode())
        self.assertEqual(token, TOKEN)
        self.assertEqual(ctx["cluster_deployment_id"], COPY)
        self.assertEqual(ctx["project"], PROJECT)
        self.assertEqual(args[-2:], ("--project", PROJECT))
        if args[:-2] == ("wait", "commit", REF, "--raw"):
            return ok(json.dumps(self.commit).encode())
        if args[:-2] == ("list", "file", REF + ":/", "--raw"):
            return ok(json.dumps(self.entry).encode() + self.extra)
        self.assertEqual(args[:-2], ("get", "file", REF + ":/report.md"))
        if isinstance(self.body, Exception):
            raise self.body
        return ok(self.body)

    def run_cli(self, success=False):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = restore.main(["--runtime", str(self.root), "--pin", str(self.pin),
                                   "--manifest", str(self.manifest), "--robot", str(self.robot)])
        self.assertEqual(status, 0 if success else 1)
        for private in (TOKEN, str(self.root), CONTENT.decode(), ROBOT["principal"], "untrusted"):
            self.assertNotIn(private, output.getvalue())
        self.assertTrue(all(not home.exists() for home in self.homes))
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "verified_read_only" if success else "unverified")
        self.assertFalse(result["dispatch_authorized"])
        self.assertEqual(result["decision"], "HOLD")
        return result

    def test_three_pinned_reads_verify_once_and_keep_hold(self):
        result = self.run_cli(success=True)
        self.assertEqual(result["manifest_sha256"], hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.assertEqual([cmd[:2] for cmd, _ in self.calls if cmd[0] in ("wait", "list", "get")],
                         [("wait", "commit"), ("list", "file"), ("get", "file")])
        self.assertFalse(self.deployments)

    def test_distinct_deployments_and_host_owned_scope_required_before_contact(self):
        for invalid in ({"source_deployment_id": COPY}, {"restored_deployment_id": SOURCE},
                        {"restored_deployment_id": "C" * 32}, {"project": "pam-another"},
                        {"principal": "robot:pam-other"}, {"repo": "evidence-a6"}, {"extra": "x"}):
            with self.subTest(invalid=invalid):
                self.files(**invalid)
                self.run_cli()
        self.files()
        self.robot.write_text(json.dumps(ROBOT | {"deployment_id": SOURCE}))
        self.run_cli()
        self.assertFalse(self.calls)

    def test_manifest_is_pinned_and_closed_even_when_rehashed(self):
        self.manifest.write_bytes(self.manifest.read_bytes() + b" ")
        self.run_cli()
        for invalid in ({"source_deployment_id": COPY}, {"project": "pam-another"}, {"repo": "evidence-a2"},
                        {"commit": "master"}, {"path": "/../report.md"}, {"sha256": "bad"},
                        {"size": 16385}, {"size": True}, {"inventory_sha256": ""}, {"extra": "value"}):
            with self.subTest(invalid=invalid):
                self.files(RECORD | invalid)
                self.run_cli()
        self.files(b'{"size":1,' + json.dumps(RECORD).encode()[1:])
        self.run_cli()
        self.assertFalse(self.calls)

    def test_unsafe_files_and_binary_never_run(self):
        for path in (self.pin, self.manifest, self.robot, self.cli):
            path.chmod(0o777)
            self.run_cli()
            path.chmod(0o700 if path == self.cli else 0o600)
        copy = self.root / "duplicate.json"
        self.pin.rename(copy)
        self.pin.symlink_to(copy)
        self.run_cli()
        self.assertFalse(self.calls)

    def test_inactive_or_wrong_cluster_never_receives_robot(self):
        self.anonymous = b"error: the auth service is not activated\n"
        self.run_cli()
        self.anonymous = ANON
        self.deployments = [SOURCE]
        self.run_cli()
        self.assertFalse(any(has_token for _, has_token in self.calls))

    def test_forward_retargeted_during_read_stops_next_authenticated_call(self):
        self.deployments = [COPY, SOURCE]
        self.run_cli()
        self.assertEqual(self.calls[-1], (("inspect", "cluster", "--raw"), False))
        self.assertFalse(any(cmd[0] == "list" for cmd, _ in self.calls))

    def test_unfinished_failed_or_misbound_commits_block(self):
        for invalid in ({"finished": ""}, {"error": "untrusted"}, {"commit": IDENTITY | {"id": "f" * 32}},
                        {"commit": IDENTITY | {"repo": IDENTITY["repo"] | {"name": "evidence-a6"}}},
                        {"commit": IDENTITY | {"repo": IDENTITY["repo"] | {"project": {"name": "other"}}}}):
            self.deployments = [COPY]
            with self.subTest(invalid=invalid), patch.dict(self.commit, invalid):
                self.run_cli()
        self.assertFalse(any(cmd[0] == "list" for cmd, _ in self.calls))

    def test_wrong_file_manifest_blocks_before_get(self):
        for invalid in ({"file_type": "DIR"}, {"size_bytes": "1"}, {"file": self.entry["file"] | {"path": "/x"}},
                        {"file": self.entry["file"] | {"commit": IDENTITY | {"id": "b" * 32}}}):
            self.deployments = [COPY] * 2
            with self.subTest(invalid=invalid), patch.dict(self.entry, invalid):
                self.run_cli()
        self.deployments = [COPY] * 2
        self.extra = json.dumps(self.entry).encode()
        self.run_cli()
        self.assertFalse(any(cmd[0] == "get" for cmd, _ in self.calls))

    def test_digest_mismatch_and_unavailable_chunk_fail_closed(self):
        for body in (CONTENT.upper(), b"", subprocess.CalledProcessError(1, ["untrusted"], stderr=TOKEN.encode())):
            self.deployments = [COPY] * 3
            self.body = body
            self.run_cli()
