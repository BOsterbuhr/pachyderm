"""Read fresh Pachyderm metadata and exact output bytes through a synthetic CLI."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.platform_pps import Deployment
from pach_harness.platform_probe import read
from test_chat_pps import raw, ref
from test_platform_pps import ManagedPachctl, PACKET, RESULT


class InspectablePachctl(ManagedPachctl):
    def dispatch(self, verb, resource, *args, data):
        if (verb, resource) == ("inspect", "commit"):
            return raw(self.commits[args[0]])
        return super().dispatch(verb, resource, *args, data=data)


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.cli = InspectablePachctl()
        self.commands = self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        d = Deployment(self.pps, "sales-stats", 2)
        self.pin = d.deploy()
        self.commit = d.start(PACKET, self.pin)
        d.verify(self.commit, self.pin, RESULT)
        self.name = d.name
        self.target = f"{d.name}@{self.commit}"
        self.pipeline = self.cli.pipelines[d.name]
        self.job = self.cli.jobs[self.target]
        self.output = self.cli.commits[self.target]
        self.node = dict(pin=self.pin, commit=self.commit, pipeline=d.name, verified=True,
                         status="completed", text=RESULT["text"],
                         output_sha256=sha256(self.cli.files[self.target + ":/agent.json"]).hexdigest())
        self.commands.reset_mock()

    def test_only_one_scoped_read_per_action_and_no_raw_details(self):
        self.pipeline.update(state="PIPELINE_STANDBY", stopped=False, last_job_state="JOB_SUCCESS",
                             auth_token="private", reason="private")
        self.job.update(reason="private", auth_token="private")
        self.job["details"]["transform"] = {"cmd": ["private"]}
        self.output.update(description="private", error="private", metadata={"private": "private"})
        self.output["direct_provenance"][0]["branch"] = {"name": "private"}
        pipeline = read(self.pps, "inspect_pipeline", self.pin)
        job = read(self.pps, "inspect_job", self.pin, self.node)
        commit = read(self.pps, "inspect_commit", self.pin, self.node)
        for row in (pipeline, job, commit):
            self.assertEqual(row["project"], "pam-chat")
            self.assertEqual(row["pipeline"], self.name)
            self.assertEqual(row["version"], "1")
            self.assertEqual(row["spec_commit"], self.pin["spec_commit"])
            self.assertNotIn("private", json.dumps(row))
        self.assertNotIn("effective_spec_json", pipeline)
        self.assertEqual(pipeline["state"], "PIPELINE_STANDBY")
        self.assertEqual((job["job"], job["state"], job["data_processed"]), (self.commit, "JOB_SUCCESS", 1))
        self.assertTrue(commit["finished"] and commit["failed"])
        self.assertEqual(commit["direct_provenance"], [
            dict(repo=self.pin["repo"], type="user", commit=self.commit),
            dict(repo=self.name, type="spec", commit=self.pin["spec_commit"])])
        self.assertEqual([c.args[0][2:] for c in self.commands.call_args_list], [
            ["inspect", "pipeline", self.name, "--raw", "--project", "pam-chat"],
            ["inspect", "job", self.target, "--raw", "--project", "pam-chat"],
            ["inspect", "commit", self.target, "--raw", "--project", "pam-chat"]])

    def test_explicit_pipeline_and_input_repo_names_use_the_same_checks(self):
        pin = dict(self.pin, pipeline="sales-stats", repo="incoming")
        node = dict(self.node, pipeline=pin["pipeline"], pin=pin)
        self.pipeline["pipeline"]["name"] = pin["pipeline"]
        self.pipeline["spec_commit"] = ref(pin["pipeline"], pin["spec_commit"], "spec")
        self.cli.pipelines[pin["pipeline"]] = self.pipeline
        target = pin["pipeline"] + "@" + self.commit
        self.job["job"]["pipeline"] = self.pipeline["pipeline"]
        self.job["output_commit"] = ref(pin["pipeline"], self.commit)
        self.job["details"]["input"]["pfs"]["repo"] = pin["repo"]
        self.cli.jobs[target] = self.job
        self.cli.commits[target] = dict(commit=self.job["output_commit"], direct_provenance=[
            self.pipeline["spec_commit"], ref(pin["repo"], self.commit)])
        self.assertEqual(read(self.pps, "inspect_pipeline", pin)["pipeline"], "sales-stats")
        self.assertEqual(read(self.pps, "inspect_job", pin, node)["input_repo"], "incoming")
        self.assertEqual(read(self.pps, "inspect_commit", pin, node)["commit"], self.commit)
        self.job["details"]["input"]["pfs"]["repo"] = "wrong"
        self.assertRaises(PipelineError, read, self.pps, "inspect_job", pin, node)

    def test_running_job_and_open_commit_are_not_output_verification(self):
        self.job.pop("finished")
        self.job.pop("data_processed")
        self.job.update(state="JOB_CREATED")
        self.output.pop("finished")
        self.node.update(status="executing", verified=False)
        job = read(self.pps, "inspect_job", self.pin, self.node)
        self.assertFalse(job["finished"])
        self.assertEqual(job["data_processed"], 0)
        self.assertNotIn("verified", job)
        self.assertTrue(job["input_details_present"])
        self.job.pop("details")
        pending = read(self.pps, "inspect_job", self.pin, self.node)
        self.assertFalse(pending["input_details_present"])
        self.assertEqual(pending["state"], "JOB_CREATED")
        with patch.dict(self.job, pipeline_version="2"):
            self.assertRaises(PipelineError, read, self.pps, "inspect_job", self.pin, self.node)
        self.assertFalse(read(self.pps, "inspect_commit", self.pin, self.node)["finished"])
        self.assertRaises(PipelineError, read, self.pps, "get_file", self.pin, self.node, "output.txt")

    def test_enforce_immutable_output_paths_and_bytes(self):
        for filename in ("output.txt", "agent.json", "digest.txt"):
            with self.subTest(filename=filename):
                path = self.target + ":/" + filename
                data = self.cli.files[path]
                row = read(self.pps, "get_file", self.pin, self.node, filename)
                self.assertEqual(row["text"].encode(), data)
                self.assertEqual(row["filename"], filename)
                self.assertEqual(row["sha256"], sha256(data).hexdigest())
                self.assertEqual(row["size_bytes"], len(data))
                self.assertEqual(self.commands.call_args.args[0][2:], ["get", "file", path, "--project", "pam-chat"])
                self.cli.files[path] = data + b"private"
                with self.assertRaises(PipelineError) as failure:
                    read(self.pps, "get_file", self.pin, self.node, filename)
                self.assertNotIn("private", str(failure.exception))

    def test_reject_invalid_reference_or_unverified_output_before_native_read(self):
        for filename in ("turn.json", "../output.txt", "/output.txt", "output.txt*", "--help", None):
            self.assertRaises(PipelineError, read, self.pps, "get_file", self.pin, self.node, filename)
        for change in (dict(commit="master"), dict(pipeline="other"), dict(pin={}), dict(verified=1),
                       dict(status="failed"), dict(status="verifying"), dict(output_sha256="x")):
            self.assertRaises(PipelineError, read, self.pps, "get_file", self.pin,
                              dict(self.node, **change), "output.txt")
        for change in (dict(pipeline="--project"), dict(repo=self.name), dict(repo="--project"), dict(spec_commit="master"), dict(version="2")):
            self.assertRaises(PipelineError, read, self.pps, "inspect_pipeline", dict(self.pin, **change))
        self.assertRaises(PipelineError, read, self.pps, "stop_job", self.pin, self.node)
        self.commands.assert_not_called()

    def test_reject_mismatched_identity_version_provenance_and_untrusted_fields(self):
        parents = self.output["direct_provenance"]
        foreign = deepcopy(self.job["job"])
        foreign["pipeline"]["project"]["name"] = "other"
        for action, record, changes in [
            ("inspect_pipeline", self.pipeline, [
                dict(version="2"), dict(pipeline=foreign["pipeline"]), dict(state="private"), dict(stopped=1),
                dict(spec_commit=ref(self.name, self.commit, "spec"))]),
            ("inspect_job", self.job, [
                dict(job=foreign), dict(pipeline_version="2"), dict(output_commit=ref("other", self.commit)),
                dict(details={"input": {}}), dict(state="private"), dict(data_total="private")]),
            ("inspect_commit", self.output, [
                dict(commit=ref("other", self.commit)), dict(direct_provenance=parents + parents),
                dict(direct_provenance=[parents[0]] * 2),
                dict(direct_provenance=[ref(self.name, self.commit, "spec"), parents[1]])])]:
            for change in changes:
                with self.subTest(action=action, change=change), patch.dict(record, change):
                    with self.assertRaises(PipelineError) as failure:
                        read(self.pps, action, self.pin, None if action == "inspect_pipeline" else self.node)
                    self.assertNotIn("private", str(failure.exception))

    def test_denied_or_malformed_read_never_retries_or_returns_diagnostics(self):
        self.commands.side_effect = [
            subprocess.CalledProcessError(1, ["private"], stderr=b"private"),
            subprocess.CompletedProcess([], 0, b'{"private":0, "private":1}'),
            subprocess.CompletedProcess([], 0, b"private")]
        for _ in range(3):
            with self.assertRaises(PipelineError) as failure:
                read(self.pps, "inspect_job", self.pin, self.node)
            self.assertNotIn("private", str(failure.exception))
        self.assertEqual(self.commands.call_count, 3)
