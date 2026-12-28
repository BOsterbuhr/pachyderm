"""Offline managed-agent checks with simulated Pachyderm and manager HTTP."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import platform_pps as native, platform_transform as worker
from pach_harness.chat_adapter import encode
from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.platform_pps import Deployment, provision_input
from test_chat_pps import CID, TID, NEXT, PROJECT, Pachctl, inputs, raw, ref


PACKET = dict(attempt_id=TID, message="synthetic $task\nπ", inputs=[{"text": "☃"}])
RESULT = dict(text="  synthetic result\nπ\r\n", count=2)


class ManagedPachctl(Pachctl):
    def __init__(self):
        super().__init__()
        self.stopped = []

    def dispatch(self, verb, resource, *args, data):
        if verb == "inspect" and resource == "pipeline" and args[0] not in self.pipelines:
            raise subprocess.CalledProcessError(1, ["private"], stderr=b"not a pipeline")
        if resource == "job":
            if verb == "inspect":
                return raw(self.jobs[args[0]])
            if verb == "stop":
                self.stopped.append(args[0])
                return b""
        return super().dispatch(verb, resource, *args, data=data)

    def complete(self, commit):
        for name, info in self.pipelines.items():
            source, = inputs(json.loads(info["effective_spec_json"]))
            if source["repo"] != self.root:
                continue
            key = name + "@" + commit
            mount = dict(pfs=dict(name="p0", repo=self.root, project="pam-chat", repo_type="user",
                                  glob="/turn.json", branch="master", commit=commit))
            self.jobs[key] = dict(job=dict(id=commit, pipeline=info["pipeline"]), details=dict(input=mount),
                                  state="JOB_SUCCESS", finished="done", pipeline_version="1",
                                  data_total="1", data_processed="1", output_commit=ref(name, commit))
            self.commits[key] = dict(commit=ref(name, commit), finished="done",
                                     direct_provenance=[info["spec_commit"], ref(self.root, commit)])
            with TemporaryDirectory() as tmp, patch.object(worker, "_poll", return_value=RESULT), \
                    patch.dict(os.environ, PACH_JOB_ID=commit, PACH_OUTPUT_COMMIT_ID=commit, p0_COMMIT=commit):
                root = Path(tmp)
                (root / "p0").mkdir()
                (root / "out").mkdir()
                (root / "p0/turn.json").write_bytes(self.files[f"{self.root}@{commit}:/turn.json"])
                worker.run(name, root)
                for file in (root / "out").iterdir():
                    self.files[key + ":/" + file.name] = file.read_bytes()


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.cli = ManagedPachctl()
        self.calls = self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.p = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.d = Deployment(self.p, "analyst", 1)

    def test_reuse_commits_and_drain_previous_revision(self):
        pin = self.d.deploy()
        self.assertFalse(self.cli.history)
        self.assertEqual(self.d.deploy(), pin)
        self.assertEqual(self.cli.writes, [("create", "repo"), ("create", "pipeline")])
        spec, = map(json.loads, self.cli.previews)
        self.assertTrue(spec["autoscaling"])
        self.assertEqual(inputs(spec)[0]["repo"], self.d.repo)
        self.assertEqual(spec["transform"]["cmd"][-1], self.d.name)
        self.assertEqual(spec["transform"]["cmd"][-2], Path(worker.__file__).read_text())
        self.assertIn("@sha256:", spec["transform"]["image"])
        self.assertEqual(set(spec["transform"]), {"image", "cmd"})
        commit = self.d.start(PACKET, pin)
        self.assertEqual(self.cli.files[f"{self.d.repo}@{commit}:/turn.json"], encode(PACKET))
        self.d.verify(commit, pin, RESULT)
        further = self.d.start(dict(PACKET, attempt_id=NEXT), pin)
        self.assertNotEqual(commit, further)
        replacement = Deployment(self.p, "analyst", 2)
        new_pin = replacement.deploy()
        self.assertNotEqual(pin["pipeline"], new_pin["pipeline"])
        self.assertNotEqual(pin["repo"], new_pin["repo"])
        self.d.verify(further, pin, RESULT)
        self.assertEqual(self.cli.stopped, [])
        for call in self.calls.call_args_list:
            self.assertEqual(call.args[0][-2:], ["--project", "pam-chat"])
            self.assertNotIn("synthetic", " ".join(call.args[0]))

    def test_refuse_bad_identifiers_defaults_and_drift(self):
        for agent, revision in [("a/b", 1), ("A", 1), ("a" * 25, 1), ("a", True), ("a", 0)]:
            self.assertRaises(PipelineError, Deployment, self.p, agent, revision)
        with patch.object(self.p, "_call", side_effect=[b"", b"{}"]):
            self.assertRaises(PipelineError, self.d.deploy)
        self.assertFalse(self.cli.writes)
        pin = self.d.deploy()
        writes = self.cli.writes.copy()
        self.assertRaises(PipelineError, self.d.start, PACKET, dict(pin, spec_commit=CID))
        self.assertRaises(PipelineError, self.d.start, {"attempt_id": "wrong"}, pin)
        for item, field, value in [
                (self.cli.repos[self.d.repo], "description", "foreign"),
                (self.cli.repos[self.d.name], "auth_info", {"roles": ["repoReader"]}),
                (self.cli.pipelines[self.d.name], "effective_spec_json", "{}"),
                (self.cli.pipelines[self.d.name], "version", "2")]:
            with patch.dict(item, {field: value}):
                self.assertRaises(PipelineError, self.d.deploy)
                self.assertRaises(PipelineError, self.d.start, PACKET, pin)
        self.assertEqual(self.cli.writes, writes)

    def test_no_replay_after_lost_reply_or_unfinished_input(self):
        pin = self.d.deploy()
        self.cli.lost = ("finish", "commit")
        with self.assertRaisesRegex(PipelineError, "unconfirmed"):
            self.d.start(PACKET, pin)
        self.cli.lost = None
        for packet in [PACKET, dict(PACKET, message="different")]:
            self.assertRaises(PipelineError, self.d.start, packet, pin)
        self.cli.history[0].pop("finished")
        self.assertRaises(PipelineError, self.d.start, dict(PACKET, attempt_id=NEXT), pin)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)

    def test_verify_job_input_provenance_result_and_digest(self):
        pin = self.d.deploy()
        commit = self.d.start(PACKET, pin)
        key = self.d.name + "@" + commit
        job = self.cli.jobs[key]
        for item, fields in [(job, {"state": "JOB_FAILURE"}), (job, {"data_skipped": "1"}),
                             (job["details"]["input"]["pfs"], {"commit": CID}),
                             (job, {"pipeline_version": "2"}), (job, {"output_commit": ref(self.d.name, CID)}),
                             (self.cli.commits[key], {"direct_provenance": []})]:
            with patch.dict(item, fields):
                self.assertRaises(PipelineError, self.d.verify, commit, pin, RESULT)
        for path in ("agent.json", "output.txt", "digest.txt"):
            with patch.dict(self.cli.files, {key + ":/" + path: b"tampered"}):
                self.assertRaises(PipelineError, self.d.verify, commit, pin, RESULT)
        self.assertRaises(PipelineError, self.d.verify, commit, pin, dict(RESULT, count=3))
        self.assertRaises(PipelineError, self.d.verify, commit, pin, {"text": " "})
        self.d.verify(commit, pin, RESULT)

    def test_abort_only_matching_running_job(self):
        pin = self.d.deploy()
        commit = self.d.start(PACKET, pin)
        key = self.d.name + "@" + commit
        job = self.cli.jobs[key]
        self.d.abort(commit, pin)
        job.update(finished=None, state="JOB_RUNNING")
        for fields in [dict(job=dict(id=CID)), dict(pipeline_version="2"), dict(state="JOB_KILLED")]:
            with patch.dict(job, fields):
                self.d.abort(commit, pin)
        self.d.abort(commit, dict(pin, spec_commit=CID))
        self.assertFalse(self.cli.stopped)
        self.d.abort(commit, pin)
        self.assertEqual(self.cli.stopped, [key])


class NamedDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.cli = ManagedPachctl()
        self.calls = self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.p = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.input = "incoming"
        self.name = "sales-stats"
        self.d = Deployment(self.p, self.name, 1, named=(self.input, CID))

    def provision(self, *, create=True):
        return provision_input(self.p, self.input, CID, create=create)

    def test_one_repo_one_pipeline_and_new_commit_per_job(self):
        self.assertRaises(PipelineError, self.provision, create=False)
        self.assertRaises(PipelineError, self.d.deploy)
        self.assertFalse(self.cli.writes)
        self.assertIsNone(self.provision())
        self.assertIn(CID, self.cli.repos[self.input]["description"])
        self.provision()
        self.provision(create=False)
        pin = self.d.deploy()
        self.assertEqual(pin, dict(pipeline=self.name, repo=self.input, version="1",
                                  spec_commit=self.cli.pipelines[self.name]["spec_commit"]["id"]))
        spec, = map(json.loads, self.cli.previews)
        self.assertNotIn("update", spec)
        self.assertIn(CID, spec["description"])
        self.assertEqual(spec["pipeline"]["name"], self.name)
        self.assertEqual(spec["input"]["pfs"]["repo"], self.input)
        self.assertEqual(spec["input"]["pfs"]["glob"], "/turn.json")
        self.assertEqual(spec["transform"]["cmd"][-1], self.name)
        self.assertEqual(self.cli.writes, [("create", "repo"), ("create", "pipeline")])
        first = self.d.start(PACKET, pin)
        self.d.verify(first, pin, RESULT)
        self.assertEqual(self.d.deploy(), pin)
        second = self.d.start(dict(PACKET, attempt_id=NEXT), pin)
        self.assertNotEqual(first, second)
        self.d.verify(second, pin, RESULT)
        self.assertEqual(self.cli.writes.count(("create", "pipeline")), 1)
        for call in self.calls.call_args_list:
            self.assertEqual(call.args[0][-2:], ["--project", "pam-chat"])

    def test_portable_named_creation_scopes_all_calls_to_configured_project(self):
        from pach_harness.platform_config import Settings
        config = Settings(portable=True, project="reports", host="manager.team.svc",
                          image="example.org/python@sha256:" + "a" * 64)
        with patch.object(native, "CONFIG", config), patch.dict(PROJECT, name=config.project), \
                patch.object(self.p, "project", config.project):
            self.provision()
            d = Deployment(self.p, self.name, 1, named=(self.input, CID))
            pin = d.deploy()
            self.assertEqual(d.spec["input"]["pfs"]["project"], config.project)
            self.assertEqual(d.spec["pipeline"]["project"], PROJECT)
            self.assertEqual(d.spec["transform"]["image"], config.image)
            self.assertIn(config.host, d.spec["transform"]["cmd"][-2])
            self.assertEqual(d.deploy(), pin)
            for call in self.calls.call_args_list:
                self.assertEqual(call.args[0][-2:], ["--project", config.project])

    def test_create_lost_ack_requires_readback_never_replays(self):
        self.cli.lost = ("create", "repo")
        self.provision()
        self.provision(create=False)
        self.cli.lost = ("create", "pipeline")
        pin = self.d.deploy()
        self.assertEqual(self.d.deploy(), pin)
        self.assertEqual(self.cli.writes, [("create", "repo"), ("create", "pipeline")])

    def test_unconfirmed_create_without_readback_is_rejected(self):
        failure = PipelineError("private diagnostics")
        for reply in (b"", failure):
            with self.subTest(reply=reply), patch.object(self.p, "_call", side_effect=[b"", reply, b""]) as call:
                with self.assertRaisesRegex(PipelineError, "unconfirmed"):
                    self.provision()
                self.assertEqual([c.args[:2] for c in call.call_args_list],
                                 [("list", "repo"), ("create", "repo"), ("list", "repo")])
        self.assertRaises(PipelineError, self.provision, create=False)
        self.assertFalse(self.cli.writes)

    def test_invalid_names_identity_and_project_rejected_before_pachctl(self):
        for name in ("A", "--raw", "a" * 25, "a-", "agent-name-v1", "in-agent-name-v1", "a/b", "a@f"):
            self.assertRaises(PipelineError, provision_input, self.p, name, CID, create=True)
            self.assertRaises(PipelineError, Deployment, self.p, name, 1, named=(self.input, CID))
            self.assertRaises(PipelineError, Deployment, self.p, self.name, 1, named=(name, CID))
        self.assertRaises(PipelineError, provision_input, self.p, self.input, "bad", create=True)
        self.assertRaises(PipelineError, provision_input, self.p, self.input, CID, create=1)
        for named in ((self.name, CID), (self.input, ""), (self.input,), "incoming"):
            self.assertRaises(PipelineError, Deployment, self.p, self.name, 1, named=named)
        self.assertRaises(PipelineError, Deployment, self.p, self.name, 2, named=(self.input, CID))
        with patch.object(self.p, "project", "elsewhere"):
            self.assertRaises(PipelineError, self.provision)
            self.assertRaises(PipelineError, Deployment, self.p, self.name, 1, named=(self.input, CID))
        self.calls.assert_not_called()

    def test_no_adoption_of_existing_inputs_or_outputs(self):
        self.cli.register(self.input, "arbitrary data")
        for create in (True, False):
            self.assertRaises(PipelineError, self.provision, create=create)
        self.assertRaises(PipelineError, self.d.deploy)
        self.assertFalse(self.cli.writes)
        self.cli.repos.clear()
        self.provision()
        self.assertRaises(PipelineError, provision_input, self.p, self.input, NEXT, create=True)
        self.cli.register(self.name, "unrelated output")
        self.assertRaises(PipelineError, self.d.deploy)
        self.assertFalse(self.cli.previews)
        self.assertEqual(self.cli.writes, [("create", "repo")])

    def test_prior_input_including_unfinished_or_auto_prevents_subscription(self):
        self.provision()
        for origin in ("AUTO", "USER"):
            self.cli.history = [dict(commit=ref(self.input, NEXT), origin={"kind": origin})]
            self.assertRaisesRegex(PipelineError, "empty input", self.d.deploy)
            self.assertIn("--all", self.calls.call_args.args[0])
        self.assertEqual(self.cli.writes, [("create", "repo")])

    def test_ownership_binding_and_spec_pins_rechecked_before_writes_or_verification(self):
        self.provision()
        pin = self.d.deploy()
        commit = self.d.start(PACKET, pin)
        writes = self.cli.writes.copy()
        for item, field, value in [
                (self.cli.repos[self.input], "repo", ref("elsewhere", CID)["repo"]),
                (self.cli.repos[self.input], "auth_info", {"roles": ["repoWriter"]}),
                (self.cli.repos[self.input], "description", "unrelated"),
                (self.cli.repos[self.name], "auth_info", {"roles": []}),
                (self.cli.pipelines[self.name], "effective_spec_json", "{}"),
                (self.cli.pipelines[self.name], "version", "2")]:
            with self.subTest(change=field), patch.dict(item, {field: value}):
                self.assertRaises(PipelineError, self.d.deploy)
                self.assertRaises(PipelineError, self.d.start, dict(PACKET, attempt_id=NEXT), pin)
                self.assertRaises(PipelineError, self.d.verify, commit, pin, RESULT)
        for altered in (dict(pin, spec_commit=NEXT), dict(pin, repo="other"), dict(pin, unexpected=True)):
            self.assertRaises(PipelineError, self.d.start, dict(PACKET, attempt_id=NEXT), altered)
            self.assertRaises(PipelineError, self.d.verify, commit, altered, RESULT)
        self.assertEqual(self.cli.writes, writes)


class TransformTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "p0").mkdir()
        (self.root / "out").mkdir()
        self.source = self.root / "p0/turn.json"
        self.enterContext(patch.dict(os.environ, PACH_JOB_ID=CID, PACH_OUTPUT_COMMIT_ID=CID, p0_COMMIT=CID))
        self.http = self.enterContext(patch.object(worker, "HTTPConnection"))
        self.conn = self.http.return_value
        self.enterContext(patch.object(worker.time, "sleep", return_value=None))

    def test_bootstrap_reprocess_and_invalid_packets_do_not_poll(self):
        worker.run("agent-a-v1", self.root)
        self.source.write_bytes(encode(PACKET))
        with patch.dict(os.environ, p0_COMMIT=TID):
            worker.run("agent-a-v1", self.root)
        with patch.dict(os.environ, PACH_JOB_ID=TID):
            self.assertRaises(ValueError, worker.run, "agent-a-v1", self.root)
        for data in [b"{}", b'{"key":1,"key":2}', encode(dict(PACKET, attempt_id="bad")), b"x" * (2 << 20) + b"x"]:
            self.source.write_bytes(data)
            self.assertRaises(ValueError, worker.run, "agent-a-v1", self.root)
        self.http.assert_not_called()
        self.assertFalse(list((self.root / "out").iterdir()))

    def test_poll_only_manager_with_digest_and_verify_exact_bytes(self):
        self.source.write_bytes(encode(PACKET))
        final = Mock(status=200)
        final.read.return_value = raw(RESULT)
        self.conn.getresponse.side_effect = [Mock(status=202), final]
        worker.run("agent-a-v1", self.root)
        self.assertEqual(self.conn.close.call_count, 2)
        self.assertEqual(self.conn.request.call_count, 2)
        for call in self.http.call_args_list:
            self.assertEqual(call.args, ("pam-manager", 8081))
        for call in self.conn.request.call_args_list:
            self.assertEqual(call.args[:2], ("POST", "/internal/datum"))
            self.assertEqual(json.loads(call.args[2]), dict(commit=CID, pipeline="agent-a-v1", attempt_id=TID,
                                                           input_sha256=sha256(encode(PACKET)).hexdigest()))
        self.assertEqual((self.root / "out/agent.json").read_bytes(), encode(RESULT))
        self.assertEqual((self.root / "out/output.txt").read_bytes(), RESULT["text"].encode())

    def test_manager_restart_retries_same_receipt(self):
        self.source.write_bytes(encode(PACKET))
        final = Mock(status=200)
        final.read.return_value = raw(RESULT)
        self.conn.getresponse.side_effect = [ConnectionRefusedError(), ConnectionResetError(),
                                             TimeoutError(), Mock(status=503), final]
        worker.run("agent-a-v1", self.root)
        self.assertEqual(self.conn.close.call_count, 5)
        calls = self.conn.request.call_args_list
        self.assertEqual(calls, [calls[0]] * 5)
        self.assertEqual((self.root / "out/agent.json").read_bytes(), encode(RESULT))

    def test_refuse_redirects_errors_malformed_responses_and_timeout(self):
        self.source.write_bytes(encode(PACKET))
        response = self.conn.getresponse.return_value
        for response.status, response.read.return_value in [(302, raw(RESULT)), (403, raw(RESULT)),
                                                            (200, b'{"text":" "}'), (200, b"[]")]:
            self.assertRaises(ValueError, worker.run, "agent-a-v1", self.root)
        response.status = 202
        with patch.object(worker.time, "monotonic", side_effect=[0, 1, 1201]):
            self.assertRaises(TimeoutError, worker.run, "agent-a-v1", self.root)
        self.assertFalse(list((self.root / "out").iterdir()))
