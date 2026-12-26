"""Synthetic B22 control. Replace the operator session and every external call."""

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import coexist
from pach_harness.live_pach import RobotCredentials, _encode, _sha


PROJECT = "pam-tree-0123456789"
ROBOT = RobotCredentials(project=PROJECT, deployment_id="D" * 32, principal="robot:pam-check-example",
                         session_token="a" * 32)
SPEC = "f" * 32
PIPELINE = {"project": {"name": PROJECT}, "name": "review-notes"}
TIMESTAMP = "2026-01-01T00:00:00Z"


def job(cid):
    count = "0" if cid == SPEC else "1"
    return dict(job=dict(pipeline=PIPELINE, id=cid), pipeline_version="1", state="JOB_SUCCESS",
                data_total=count, data_processed=count, created=TIMESTAMP, started=TIMESTAMP,
                finished="2026-01-01T00:00:01Z")


class Client:
    _spec_id = SPEC
    _pipeline = PIPELINE
    project = PROJECT
    pachctl = "isolated-pachctl"

    def __init__(self):
        self.packets = []
        self.jobs = [job(SPEC)]
        self.changed = {}
        self.revision = SPEC

    def probe(self):
        return "2.12.2"

    def provision(self, *, existing_project):
        assert existing_project

    def run(self, packet):
        self.packets.append(packet)
        cid = f"{len(self.packets):032x}"
        size, digest = len(_encode(packet)), _sha(_encode(packet))
        self.before_upload(PROJECT, SPEC, "tasks", cid, size, digest)
        self.jobs.append(job(cid))
        receipt = dict(project=PROJECT, pipeline="review-notes", commit=cid, output_commit=cid, job=cid,
                       image=coexist.TRANSFORM, output=packet, sha256=digest,
                       pipeline_version=1, spec_commit=SPEC)
        return receipt | self.changed

    def _revision(self):
        return self.revision

    def _cmd(self, *args):
        assert args == ("list", "job", "--expand", "--history", "all", "--raw")
        return b"".join(_encode(info) for info in self.jobs)


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.case = self.root / PROJECT
        self.client = Client()
        self.did_close = False
        self.cleanup_failure = False
        self.access = []
        self.grant_change_at = None
        self.factory = self.enterContext(patch.object(coexist, "LivePach", return_value=self.client))
        self.open_session = self.enterContext(patch.object(coexist.native_dispatch, "session",
                                                          side_effect=self.session))
        self.enterContext(patch.object(coexist.pach_auth, "_read", side_effect=self.grants))

    @contextmanager
    def session(self, root, project, *, provision, reports):
        self.assertEqual((root, project, provision, reports), (self.root, PROJECT, True, True))
        self.assertEqual((self.case / "native-tree.json").read_bytes(), _encode(dict(project=PROJECT, schema=1)))
        yield ROBOT
        self.did_close = True
        if self.cleanup_failure:
            raise RuntimeError(ROBOT.session_token)

    def grants(self, cli, *args, token):
        self.assertEqual(cli, self.client.pachctl)
        self.assertEqual(token, ROBOT.session_token)
        self.access.append(args)
        if self.grant_change_at == len(self.access):
            return "changed: [projectOwner]\n"
        if args == ("auth", "get", "project", PROJECT):
            return f"{ROBOT.principal}: [projectWriter]\npach:root: [projectOwner]\n"
        self.assertEqual(args[:3], ("auth", "get", "repo"))
        self.assertEqual(args[4:], ("--project", PROJECT))
        role = {"tasks": "repoReader", "review-notes": "repoWriter"}[args[3]]
        return f"{ROBOT.principal}: [repoOwner]\npipeline:{PROJECT}/review-notes: [{role}]\n"

    def invoke(self, raw=b"during\nafter\n", *, success=False, project=PROJECT):
        reader, writer = os.pipe()
        with os.fdopen(writer, "wb") as f:
            f.write(raw)
        output = io.StringIO()
        with os.fdopen(reader, "rb") as stream, patch.object(coexist.sys, "stdin", stream), redirect_stdout(output):
            status = coexist.main(["--native", "--runtime", str(self.root), "--project", project])
        self.assertEqual(status, 0 if success else 1)
        self.assertNotIn(ROBOT.session_token, output.getvalue())
        self.assertNotIn(ROBOT.principal, output.getvalue())
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        summary = rows.pop()
        self.assertEqual(summary["decision"], "HOLD")
        if summary["status"] != "unverified":
            self.assertTrue(self.did_close)
            self.assertTrue(summary["session_revoked"])
            self.assertEqual(summary["receipts"], rows)
            self.assertEqual(json.loads((self.case / "coexist.json").read_bytes()), summary)
        return summary

    def test_control_is_distinct_verified_and_never_claims_overlap(self):
        summary = self.invoke(success=True)
        self.assertEqual(summary["status"], "samples_verified")
        self.assertFalse(summary["independent_owner"])
        self.assertFalse(summary["overlap_verified"])
        self.assertEqual(self.factory.call_args.kwargs["credentials"], ROBOT)
        self.assertEqual(self.factory.call_args.kwargs["image"], coexist.TRANSFORM)
        self.assertEqual(self.factory.call_args.kwargs["node"], "desktop-worker")
        self.assertEqual(self.factory.call_args.args, ("grpc://127.0.0.1:30650",))
        self.assertEqual([p["phase"] for p in self.client.packets], ["before", "during", "after"])
        rows = summary["receipts"]
        self.assertEqual(len({row["job"] for row in rows}), 3)
        self.assertEqual(len({row["sha256"] for row in rows}), 3)
        self.assertEqual(len({row["grants_sha256"] for row in rows}), 1)
        self.assertEqual(len(self.access), 21)
        for row in rows:
            self.assertTrue(row["empty_bootstrap"])
            self.assertEqual(row["input_commit"], row["output_commit"])
            self.assertEqual(row["spec_commit"], SPEC)
            record = self.case / (row["phase"] + "-input.json")
            self.assertEqual(json.loads(record.read_bytes())["commit"], row["job"])
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            self.assertLessEqual(row["elapsed_ms"], 1000 * row["deadline_seconds"])

    def test_eof_closes_session_without_extra_job(self):
        summary = self.invoke(b"during\n")
        self.assertEqual(summary["reason"], "input_closed")
        self.assertEqual(len(self.client.packets), 2)

    def test_wrong_phase_is_never_executed(self):
        result = self.invoke(b"after\n")
        self.assertEqual(result["reason"], "unexpected_input")
        self.assertEqual(len(self.client.packets), 1)

    def test_bad_project_and_reused_case_never_provision(self):
        self.invoke(project="pam-tree-../other")
        self.case.mkdir()
        self.invoke()
        self.open_session.assert_not_called()

    def test_session_cleanup_failure_does_not_report_success(self):
        self.cleanup_failure = True
        result = self.invoke()
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("session_revoked", result)
        self.assertFalse((self.case / "coexist.json").exists())

    def test_grant_drift_stops_before_next_write(self):
        self.grant_change_at = 10
        result = self.invoke()
        self.assertEqual(result["reason"], "unexpected_project_bindings")
        self.assertEqual(len(self.client.packets), 1)

    def test_output_or_spec_drift_blocks_progress(self):
        self.client.changed = {"sha256": "e" * 64}
        self.assertEqual(self.invoke()["reason"], "receipt_mismatch")
        self.assertEqual(len(self.client.packets), 1)
        self.assertTrue((self.case / "before-input.json").is_file())

    def test_revision_change_blocks(self):
        self.client.revision = "d" * 32
        self.assertEqual(self.invoke()["reason"], "control_changed")

    def test_unexpected_job_blocks(self):
        self.client.jobs.append(job("e" * 32))
        self.assertEqual(self.invoke()["reason"], "job_inventory_changed")

    def test_deadline_miss_and_input_timeout_abort(self):
        with patch.object(coexist.time, "monotonic", side_effect=[0.0, 1.0, 182.0]):
            self.assertEqual(self.invoke()["reason"], "deadline_missed")
        with patch.object(coexist.select, "select", return_value=([], [], [])):
            with self.assertRaisesRegex(coexist._Hold, "window_expired"):
                coexist._trigger(coexist.sys.stdin, "during", coexist.time.monotonic() + 10)

    def test_inventory_rejects_identity_and_processing_mismatch(self):
        for update in ({"state": "JOB_FAILURE"}, {"pipeline_version": "2"}, {"data_processed": "1"},
                       {"job": {"pipeline": {"name": "other"}, "id": SPEC}}, {"started": "2027-01-01T00:00:00Z"}):
            with self.subTest(update=update), patch.dict(self.client.jobs[0], update), self.assertRaises(coexist._Hold):
                coexist._jobs(self.client, SPEC, set())
        self.client.jobs.clear()
        self.assertEqual(coexist._jobs(self.client, SPEC, set()), {})
