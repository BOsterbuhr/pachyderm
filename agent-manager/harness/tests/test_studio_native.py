"""Offline native Studio tests. All bytes and CLI responses are synthetic."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.studio_native import NativeError, StudioNative


PROJECT = {"name": "pam-agents"}
PIPELINE = {"name": "agent-review", "project": PROJECT}
SPEC = "1" * 32
RUN = "f" * 32
OWNER = "user:reviewer@pam.local"


def ref(repo, cid, kind="user"):
    return dict(id=cid, repo=dict(project=PROJECT, name=repo, type=kind))


def raw(**obj):
    return json.dumps(obj).encode()


class NativeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "spec").write_text(SPEC)
        self.native = StudioNative(Path("/usr/local/bin/pachctl"), root)
        self.events = []
        self.emit = lambda *e: self.events.append(e)

    def test_operator_binding_and_subprocess_environment(self):
        with patch("subprocess.run") as run:
            self.assertFalse(self.native.permitted("user:peer@pam.local"))
            run.assert_not_called()
            run.return_value.stdout = f"{OWNER}: [projectViewer]\n".encode()
            self.assertTrue(self.native.permitted(OWNER))
            self.assertEqual(run.call_args.args[0][2:], ["auth", "get", "project", "pam-agents"])
            self.assertEqual(set(run.call_args.kwargs["env"]), {"HOME", "PACH_CONFIG"})
            run.return_value.stdout = f"{OWNER}: [projectOwner]".encode()
            self.assertFalse(self.native.permitted(OWNER))
            run.side_effect = subprocess.TimeoutExpired("private", 20)
            self.assertFalse(self.native.permitted(OWNER))

    def test_repo_access_needs_exact_subject_role_and_project(self):
        with patch("subprocess.run") as run:
            self.assertFalse(self.native.repo_permitted(OWNER, "other"))
            self.assertFalse(self.native.repo_permitted("user:peer@pam.local", "agent-inputs"))
            run.assert_not_called()
            run.return_value.stdout = f"{OWNER}: [repoWriter]\n".encode()
            self.assertTrue(self.native.repo_permitted(OWNER, "agent-inputs"))
            self.assertEqual(run.call_args.args[0][2:],
                             ["auth", "get", "repo", "agent-inputs", "--project", "pam-agents"])
            self.assertFalse(self.native.repo_permitted(OWNER, "agent-reports"))
            run.return_value.stdout = f"{OWNER}: [repoReader]\n".encode()
            self.assertTrue(self.native.repo_permitted(OWNER, "agent-reports"))
            run.return_value.stdout = b"robot:publisher: [repoReader]"
            self.assertFalse(self.native.repo_permitted(OWNER, "agent-reports"))

    def test_read_resolves_head_once_and_links_exact_commit(self):
        commit = ref("agent-inputs", RUN)
        with patch.object(self.native, "_call", side_effect=[
                raw(commit=commit, finished="then"),
                raw(file=dict(commit=commit, path="/a/b.txt"), file_type="FILE", size_bytes="2"),
                "é".encode()]) as call:
            self.assertEqual(self.native.read("agent-inputs", "/a/b.txt", self.emit), "é")
            self.assertEqual([c.args[2] for c in call.call_args_list],
                             ["agent-inputs@master"] + [f"agent-inputs@{RUN}:/a/b.txt"] * 2)
            self.assertEqual(self.events[0][3], dict(repo="agent-inputs", path="/a/b.txt", commit=RUN))

    def test_read_rejects_invalid_scope_unresolved_or_oversized_files(self):
        with patch.object(self.native, "_call") as call:
            for repo, path in [("other", "/brief.txt")] + [
                    ("agent-inputs", p) for p in ("a", "/a/../b", "//x", "/.", "/?", "/é", "/*", "/a:b")]:
                with self.assertRaises(NativeError):
                    self.native.read(repo, path, self.emit)
            call.assert_not_called()
            commit = ref("agent-inputs", RUN)
            for info in [dict(commit=commit), dict(commit=commit, finished="now", error="bad"),
                         dict(commit=ref("other", RUN), finished="now")]:
                call.side_effect = [raw(**info)]
                with self.assertRaises(NativeError):
                    self.native.read("agent-inputs", "/a", self.emit)
            for cid, size in [(SPEC, "4"), (RUN, "32769")]:
                call.side_effect = [raw(commit=commit, finished="now"),
                                    raw(file=dict(commit=ref("agent-inputs", cid), path="/a"),
                                        file_type="FILE", size_bytes=size)]
                with self.assertRaises(NativeError):
                    self.native.read("agent-inputs", "/a", self.emit)
            self.assertFalse(self.events)

    def responses(self, data=b"report", cid=RUN):
        src, out = ref("agent-reports", cid), ref("agent-review", cid)
        spec = ref("agent-review", SPEC, "spec")
        pfs = dict(project="pam-agents", name="agent-reports", repo="agent-reports",
                   repo_type="user", glob="/report.md", branch="master", commit=cid)
        return [raw(pipeline=PIPELINE, version="1", spec_commit=spec), cid.encode(), b"", b"",
                raw(commit=src, finished="then"), data,
                raw(job=dict(id=cid, pipeline=PIPELINE), state="JOB_SUCCESS", finished="now",
                    pipeline_version="1", data_processed="1", data_total="1", output_commit=out,
                    details=dict(input=dict(pfs=pfs))),
                raw(commit=out, finished="now", direct_provenance=[src, spec]),
                (sha256(data).hexdigest() + "  report.md\n").encode()]

    def test_distinct_reports_replace_and_verify_against_exact_jobs(self):
        replies = self.responses() + self.responses(b"second", "2" * 32)
        with patch.object(self.native, "_call", side_effect=replies) as call:
            self.native.publish(RUN, "report", self.emit)
            self.native.publish("e" * 32, "second", self.emit)
            calls = call.call_args_list
            for i, cid, data in ((0, RUN, b"report"), (9, "2" * 32, b"second")):
                target = f"agent-reports@{cid}:/report.md"
                self.assertEqual(calls[i + 2].args, ("put", "file", target, "--file", "-"))
                self.assertEqual(calls[i + 2].kwargs["data"], data)
                self.assertEqual(calls[i + 5].args, ("get", "file", target))
                self.assertEqual(calls[i + 6].args, ("wait", "job", f"agent-review@{cid}", "--raw"))
            self.assertEqual([e[3]["job"] for e in self.events if e[3].get("status") == "success"],
                             [RUN, "2" * 32])

    def test_revision_drift_blocks_writes(self):
        for changed in ({"stopped": True}, {"version": "2"}, {"spec_commit": ref("agent-review", RUN, "spec")}):
            response = raw(**(json.loads(self.responses()[0]) | changed))
            with patch.object(self.native, "_call", side_effect=[response]) as call:
                with self.assertRaises(NativeError):
                    self.native.publish(RUN, "report", self.emit)
                self.assertEqual(call.call_count, 1)

    def test_wrong_report_job_lineage_or_digest_cannot_emit_success(self):
        for offset, original, other in ((5, b"report", b"other"), (6, b"JOB_SUCCESS", b"JOB_FAILURE"),
                                        (6, b"master", b"wrong"), (7, SPEC.encode(), RUN.encode()),
                                        (8, b"report.md", b"digest.md")):
            responses = self.responses()
            self.assertIn(original, responses[offset])
            responses[offset] = responses[offset].replace(original, other)
            with patch.object(self.native, "_call", side_effect=responses):
                with self.assertRaisesRegex(NativeError, RUN):
                    self.native.publish(RUN, "report", self.emit)
        self.assertFalse(any(e[3].get("status") == "success" for e in self.events))

    def test_lost_mutation_responses_are_never_retried_or_logged(self):
        for stop in (1, 2, 3):
            responses = [subprocess.CompletedProcess([], 0, b) for b in self.responses()[:stop]]
            with patch("subprocess.run", side_effect=[
                    *responses, subprocess.CalledProcessError(1, ["private"], stderr=b"private")]) as call:
                with self.assertRaisesRegex(NativeError, RUN) as exc:
                    self.native.publish(RUN, "private", self.emit)
                self.assertNotIn("private", str(exc.exception))
                self.assertEqual(call.call_count, stop + 1)
            self.assertFalse(self.events)
