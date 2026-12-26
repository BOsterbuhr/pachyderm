"""Offline M03 to M04 handoff using the real LivePach protocol over synthetic PPS."""
from dataclasses import replace
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness.handle_job import HandleJobError, run
from pach_harness.live_pach import LivePach, PachError, RobotCredentials, _encode, _sha
from pach_harness.pilot import TRANSFORM

if __package__:
    from . import test_live_pach as fake
else:
    import test_live_pach as fake


PROJECT = "pam-tree-123456789a"
PIPELINE = dict(name="review-notes", project=dict(name=PROJECT))
WRITER = RobotCredentials(project=PROJECT, deployment_id="d" * 32,
                          principal="robot:pam-writer", session_token="e" * 32)
HANDLE = "a" * 32
REPORT = b"HOLD. Short by 100m."
ROW = dict(tenant="synthetic", project=PROJECT, actor="a1", run_id="b" * 32,
           handle_id=HANDLE, owner="a2", repo="evidence-a2", path="/report.md",
           state="verified", commit="c" * 32, sha256=_sha(REPORT), size=len(REPORT))


def writer(cluster, credentials=WRITER):
    client = LivePach(fake.ENDPOINT, project=credentials.project, image=TRANSFORM, node="desktop-worker",
                      credentials=credentials, pachctl="/synthetic/pachctl")
    client._cmd = cluster
    return client


class HandleJobTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(fake, "PROJECT", PROJECT))
        self.enterContext(patch.object(fake, "PIPELINE", PIPELINE))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "job.jsonl"
        self.cluster = fake.Cluster()
        self.client = writer(self.cluster)
        # The operator already prepared this project, repo and v1 pipeline.
        self.cluster.spec = self.client._spec
        self.client._spec_id = self.client._revision()
        self.resolve = Mock(return_value=(dict(ROW, extra="omitted"), REPORT))

    def invoke(self, create=False, **overrides):
        client = self.client if create else writer(self.cluster)
        args = dict(client=client, resolve=self.resolve, handle_id=HANDLE, create=create)
        return run(self.path, **(args | overrides))

    def test_fresh_process_rechecks_after_publish_reply_was_lost(self):
        publish = self.client.publish

        def lose(packet):
            publish(packet)
            raise TimeoutError("private failure")

        with patch.object(self.client, "publish", lose), self.assertRaisesRegex(
                HandleJobError, "^publication_unknown$"):
            self.invoke(create=True)
        self.assertIsNone(self.client.before_upload)
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2)
        # Only the binding file survives. The simulated cluster is external
        # to the recovered client, just like the native deployment.
        restart = """
import json, sys
sys.path.insert(0, "tests")
from test_handle_job import fake, writer, PROJECT, PIPELINE, HANDLE, ROW, REPORT, run
fake.PROJECT, fake.PIPELINE = PROJECT, PIPELINE
cluster = fake.Cluster()
cluster.spec, files = json.load(sys.stdin)
cluster.files = {k:(p,raw.encode()) for k,(p,raw) in files.items()}
reader = writer(cluster)
result = run(sys.argv[1], client=reader, resolve=lambda handle:(ROW, REPORT), handle_id=HANDLE)
assert reader._spec_id is None and not reader._bindings
assert all(op[0] in ("inspect","wait","get","list") for op in cluster.commands)
print(json.dumps(result))
"""
        files = {key: (path, data.decode()) for key, (path, data) in self.cluster.files.items()}
        reply = subprocess.run([sys.executable, "-B", "-S", "-W", "error", "-c", restart, self.path],
                               input=json.dumps([self.cluster.spec, files]), text=True, capture_output=True,
                               timeout=10, check=True, cwd=Path(__file__).resolve().parents[1])
        result = json.loads(reply.stdout)
        saved = self.path.read_bytes()
        self.assertEqual(len(saved.splitlines()), 3)
        self.assertEqual(result, self.invoke())
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(result["source_commit"], ROW["commit"])
        self.assertEqual(result["source_sha256"], _sha(REPORT))
        self.assertEqual(result["handle_id"], HANDLE)
        self.assertEqual(result["job"], result["output_commit"])
        self.assertEqual(result["job"], result["commit"])
        self.assertEqual((result["pipeline_version"], result["spec_commit"]), (1, fake.SPEC))
        self.assertNotIn("output", result)
        task = self.cluster.files["tasks@" + result["job"]][1]
        self.assertEqual(result["sha256"], _sha(task))
        for value in (REPORT, WRITER.session_token.encode(), b"omitted"):
            self.assertNotIn(value, saved + task)
        self.assertEqual(self.cluster.count, 1)

    def test_failed_native_preflight_preserves_path_for_first_publication(self):
        with patch.object(self.client, "_revision", side_effect=PachError("offline")), \
                self.assertRaisesRegex(HandleJobError, "^pipeline_unavailable$"):
            self.invoke(create=True)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.cluster.count, 0)
        receipt = self.invoke(create=True)
        self.assertEqual(self.invoke(), receipt)
        self.assertEqual(self.cluster.count, 1)

    def test_revision_change_after_preflight_holds_without_publication(self):
        with patch.object(self.client, "_revision", side_effect=[fake.SPEC, "5" * 32]), \
                self.assertRaisesRegex(HandleJobError, "^publication_unknown$"):
            self.invoke(create=True)
        self.assertEqual(len(self.path.read_bytes().splitlines()), 1)
        with self.assertRaises(HandleJobError):
            self.invoke(create=True)
        with self.assertRaisesRegex(HandleJobError, "^publication_unknown$"):
            self.invoke()
        self.assertEqual(self.cluster.count, 0)

    def test_unconfirmed_start_and_missing_binding_never_publish(self):
        with self.assertRaises(HandleJobError):
            self.invoke()
        with patch.object(self.client, "publish", side_effect=TimeoutError), self.assertRaisesRegex(
                HandleJobError, "publication_unknown"):
            self.invoke(create=True)
        with self.assertRaisesRegex(HandleJobError, "publication_unknown"):
            self.invoke()
        with self.assertRaises(HandleJobError):
            self.invoke(create=True)
        self.assertEqual(self.cluster.count, 0)

    def test_open_commit_is_pinned_before_upload_and_cannot_be_replaced(self):
        def interrupt(*args, **kwargs):
            if args[:2] == ("put", "file"):
                _, binding = self.path.read_bytes().splitlines()
                self.assertEqual(args[2], "tasks@" + json.loads(binding)["commit"] + ":/task.json")
                raise SystemExit
            return self.cluster(*args, **kwargs)

        self.client._cmd = interrupt
        with self.assertRaises(SystemExit):
            self.invoke(create=True)
        with self.assertRaisesRegex(HandleJobError, "missing_or_mismatched_result"):
            self.invoke()
        self.assertEqual(self.cluster.count, 1)
        self.assertFalse(self.cluster.files)

    def test_lost_wait_reply_and_reauthorization_on_every_read(self):
        wait = LivePach.wait

        def lose(client, commit):
            wait(client, commit)
            raise TimeoutError

        with patch.object(LivePach, "wait", lose), self.assertRaisesRegex(
                HandleJobError, "missing_or_mismatched_result"):
            self.invoke(create=True)
        result = self.invoke()
        self.resolve.side_effect = PermissionError("private")
        with self.assertRaisesRegex(HandleJobError, "^handle_unavailable$"):
            self.invoke()
        self.assertEqual(self.resolve.call_count, 3)
        self.resolve.side_effect = None
        self.assertEqual(self.invoke(), result)
        self.assertEqual(self.cluster.count, 1)

    def test_reject_substituted_handle_scope_commit_and_bytes(self):
        self.invoke(create=True)
        other = "f" * 32
        for change in (dict(tenant="other"), dict(project="pam-tree-1123456789"), dict(actor="a3"),
                       dict(owner="a4", repo="evidence-a4"), dict(repo="evidence-a3"), dict(path="/other"),
                       dict(run_id=other), dict(handle_id=other), dict(commit=other), dict(state="pending"),
                       dict(size=True), dict(sha256="d" * 64)):
            self.resolve.return_value = dict(ROW, **change), REPORT
            with self.subTest(change=change), self.assertRaises(HandleJobError):
                self.invoke(handle_id=change.get("handle_id", HANDLE))
        changed = b"PASS"
        for row in (ROW, dict(ROW, sha256=_sha(changed), size=len(changed))):
            self.resolve.return_value = row, changed
            with self.assertRaises(HandleJobError):
                self.invoke()
        self.assertEqual(self.cluster.count, 1)

    def test_missing_or_substituted_input_output_spec_and_job(self):
        result = self.invoke(create=True)
        for repo in ("tasks", "review-notes"):
            key = repo + "@" + result["job"]
            with patch.dict(self.cluster.files):
                path, body = self.cluster.files.pop(key)
                with self.assertRaisesRegex(HandleJobError, "missing_or_mismatched_result"):
                    self.invoke()
                self.cluster.files[key] = path, b"!" + body[1:]
                with self.assertRaisesRegex(HandleJobError, "missing_or_mismatched_result"):
                    self.invoke()
        for changes in (dict(job=dict(pipeline=PIPELINE, id="5" * 32)), dict(state="JOB_FAILURE"),
                        dict(pipeline_version="2"), dict(data_processed="0"), dict(output_commit={})):
            with patch.dict(self.cluster.job_changes, changes), self.assertRaisesRegex(
                    HandleJobError, "missing_or_mismatched_result"):
                self.invoke()
        with patch.dict(self.cluster.output_changes, direct_provenance=[]), self.assertRaises(HandleJobError):
            self.invoke()
        with patch.object(fake, "SPEC", "3" * 32), self.assertRaises(HandleJobError):
            self.invoke()
        with patch.object(self.cluster, "spec", dict(self.client._spec, description="other")), \
                self.assertRaises(HandleJobError):
            self.invoke()
        self.assertEqual(self.invoke(), result)
        self.assertEqual(self.cluster.count, 1)

    def test_private_locked_binding_and_immutable_receipt(self):
        self.invoke(create=True)
        saved = self.path.read_bytes()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with self.assertRaises(HandleJobError):
                self.invoke()
        with self.assertRaises(HandleJobError):
            self.invoke(create=True)
        self.path.chmod(0o644)
        with self.assertRaises(HandleJobError):
            self.invoke()
        self.path.chmod(0o600)
        for index, key in enumerate(("spec_commit", "commit", "output_commit")):
            rows = [json.loads(line) for line in saved.splitlines()]
            rows[index][key] = "4" * 32
            self.path.write_bytes(b"".join(_encode(row) + b"\n" for row in rows))
            with self.assertRaises(HandleJobError):
                self.invoke()
        self.path.write_bytes(saved[:-1])
        with self.assertRaises(HandleJobError):
            self.invoke()
        self.assertEqual(self.cluster.count, 1)

    def test_scoped_writer_and_stopped_readback(self):
        self.resolve.return_value = dict(ROW, owner="a6", repo="evidence-a6"), REPORT
        result = self.invoke(create=True)
        for change in (dict(deployment_id="y" * 32), dict(principal="robot:pam-other")):
            with self.assertRaises(HandleJobError):
                self.invoke(client=writer(self.cluster, replace(WRITER, **change)))

        def stopped(*args, **kw):
            raw = self.cluster(*args, **kw)
            return _encode(dict(json.loads(raw), stopped=True)) if args[:2] == ("inspect", "pipeline") else raw

        fresh = writer(stopped)
        self.assertEqual(self.invoke(client=fresh), result)
        with self.assertRaises(PachError):
            fresh.publish({"test": 1})
        self.assertEqual(self.cluster.count, 1)
