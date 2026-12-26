"""Offline tests of the host transport. No cluster, CLI, model or network required."""

import hashlib
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from pach_harness.live_pach import LivePach, PachError


ENDPOINT = "grpc://127.0.0.1:30650"
PROJECT = "pam-test-012"
IMAGE = "busybox@sha256:" + "f" * 64
SPEC = "d" * 32
VERSION = b'{"major":2,"minor":12,"micro":2}'
PIPELINE = {"name": "review-notes", "project": {"name": PROJECT}}


def ref(repo, cid, kind="user"):
    return {"repo": {"name": repo, "type": kind, "project": {"name": PROJECT}}, "id": cid}


def encode(data):
    return json.dumps(data).encode()


class Cluster:
    """Subset of pachctl 2.12.2 raw responses, including concatenated JSON objects."""

    def __init__(self):
        self.commands = []
        self.files = {}
        self.spec = None
        self.job_changes = {}
        self.output_changes = {}
        self.lose_reply = ()
        self.heads = {}
        self.count = 0

    def __call__(self, *args, data=b""):
        op = args[:2]
        self.commands.append(op)
        lost = op == self.lose_reply
        if args[0] == "version":
            return VERSION + VERSION
        if op in (("create", "project"), ("create", "repo")):
            return b""
        if op == ("create", "pipeline"):
            if "--dry-run" in args:
                return data
            self.spec = json.loads(data)
            return b""
        if op == ("inspect", "pipeline"):
            return encode({"pipeline": PIPELINE, "type": "PIPELINE_TYPE_TRANSFORM", "version": "1",
                           "spec_commit": ref("review-notes", SPEC, "spec"),
                           "effective_spec_json": json.dumps(self.spec)})
        target, _, path = args[2].partition(":")
        repo, _, cid = target.partition("@")
        if op == ("start", "commit"):
            assert cid == "master"
            self.count += 1
            cid = f"{self.count:032x}"
            self.heads[repo] = {"commit": ref(repo, cid), "description": args[4]}
            if not lost:
                return cid.encode() + b"\n"
        elif op == ("inspect", "commit"):
            if cid == "master":
                return encode(self.heads[repo])
            return encode({"commit": ref(repo, cid), "finishing": "now"})
        elif op == ("put", "file"):
            assert args[3:] == ("--file", "-")
            self.files[target] = (path, data)
            if not lost:
                return b""
        elif op == ("finish", "commit"):
            if repo == "tasks":
                self.files["review-notes@" + cid] = self.files[target]
            if not lost:
                return b""
        elif op == ("wait", "commit"):
            info = {"commit": ref(repo, cid), "finished": "now"}
            if repo == "review-notes":
                info["direct_provenance"] = [ref(repo, SPEC, "spec"), ref("tasks", cid)]
                info.update(self.output_changes)
            return encode(info)
        elif op == ("wait", "job"):
            pfs = {"project": PROJECT, "repo": "tasks", "repo_type": "user", "name": "tasks",
                   "branch": "master", "glob": "/task.json", "commit": cid}
            job = {"job": {"pipeline": PIPELINE, "id": cid}, "pipeline_version": "1",
                   "state": "JOB_SUCCESS", "finished": "now", "data_processed": "1",
                   "details": {"input": {"pfs": pfs}, "transform": self.spec["transform"]},
                   "data_total": "1", "output_commit": ref(repo, cid)}
            job.update(self.job_changes)
            return encode(job)
        elif op == ("list", "file"):
            assert path == "/" and args[3:] == ("--raw",)
            name, body = self.files[target]
            return encode({"file": {"path": name, "commit": ref(repo, cid)},
                           "file_type": "FILE", "size_bytes": str(len(body))})
        elif op == ("get", "file"):
            name, body = self.files[target]
            assert path == name
            return body
        else:
            raise AssertionError(args)
        raise PachError("lost reply")


class TransportTests(unittest.TestCase):
    def test_isolated_configuration_for_each_command(self):
        with patch("pach_harness.live_pach.subprocess.run") as execute:
            homes = []

            def invoke(cmd, *, env, **kwargs):
                homes.append(Path(env["HOME"]))
                self.assertEqual(set(env), {"HOME", "PACH_CONFIG"})
                config = json.loads(Path(env["PACH_CONFIG"]).read_text())
                self.assertEqual(config["v2"]["contexts"], {"pam": {"pachd_address": ENDPOINT}})
                self.assertFalse(config["v2"]["metrics"])
                self.assertEqual(kwargs["timeout"], 17)
                self.assertTrue(kwargs["check"])
                self.assertNotIn("shell", kwargs)
                if "version" in cmd:
                    self.assertNotIn("--project", cmd)
                    return subprocess.CompletedProcess(cmd, 0, VERSION + VERSION)
                if "project" in cmd:
                    self.assertEqual(cmd[-2:], ["project", PROJECT])
                    return subprocess.CompletedProcess(cmd, 0, b"")
                self.assertEqual(cmd[-2:], ["--project", PROJECT])
                raise subprocess.CalledProcessError(1, cmd, stderr=b"do-not-log-this")

            execute.side_effect = invoke
            pach = LivePach(ENDPOINT, project=PROJECT, image=IMAGE, timeout=17)
            with self.assertRaises(PachError) as error:
                pach.provision()
            self.assertNotIn("do-not-log-this", str(error.exception))
            self.assertEqual(len(homes), 3)
            self.assertFalse(any(home.exists() for home in homes))

    def test_reject_configuration_and_mismatched_versions_before_writes(self):
        for kw in ({"endpoint": "grpc://pachd:30650"}, {"endpoint": "grpc://127.0.0.1:0"},
                   {"endpoint": "grpc://127.0.0.1:30650/a"}, {"project": "default"},
                   {"project": "pam-../other"}, {"node": "--flag"}, {"image": "busybox:latest"},
                   {"image": "someone/unknown:1.1"}):
            with self.subTest(kw=kw), self.assertRaises(PachError):
                LivePach(**({"endpoint": ENDPOINT, "project": PROJECT, "image": IMAGE} | kw))
        pach = LivePach(ENDPOINT, project=PROJECT, image=IMAGE)
        for reply in (VERSION, VERSION + b"{}", b"{}" + VERSION, VERSION * 3):
            with patch.object(pach, "_cmd", return_value=reply) as run, self.assertRaises(PachError):
                pach.provision()
            run.assert_called_once()

    def test_dry_run_rejects_injected_defaults(self):
        pach = LivePach(ENDPOINT, project=PROJECT, image=IMAGE)
        with patch.object(pach, "_cmd", side_effect=[VERSION * 2, b"", b"", b'{"egress":{}}']) as run:
            with self.assertRaises(PachError):
                pach.provision()
            self.assertEqual(run.call_count, 4)
            self.assertIn("--dry-run", run.call_args.args)


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.pach = LivePach(ENDPOINT, project=PROJECT, image=IMAGE, node="desktop-worker")
        self.cluster = Cluster()
        self.pach._cmd = self.cluster
        self.pach.provision()

    def test_two_packets_are_exact_and_earlier_outputs_remain_readable(self):
        spec = self.cluster.spec
        self.assertEqual(spec["schedulingSpec"]["nodeSelector"], {"kubernetes.io/hostname": "desktop-worker"})
        self.assertEqual(spec["input"]["pfs"]["glob"], "/task.json")
        self.assertEqual(spec["transform"]["image"], IMAGE)
        self.assertEqual(spec["pipeline"], PIPELINE)
        for key in ("resourceRequests", "sidecarResourceRequests"):
            self.assertEqual(spec[key], {"cpu": 0.05, "disk": "128Mi", "memory": "128Mi"})
        first = self.pach.publish({"id": 1})
        second = self.pach.run({"id": 2})
        self.assertEqual(self.cluster.files["tasks@" + second["commit"]], ("/task.json", b'{"id":2}'))
        self.assertEqual(self.pach.wait(first)["output"], {"id": 1})
        self.assertEqual(second["output"], {"id": 2})
        self.assertEqual(second["sha256"], hashlib.sha256(b'{"id":2}').hexdigest())
        self.assertEqual(second["pipeline_version"], 1)
        self.assertEqual(second["image"], IMAGE)
        self.assertEqual(second["data_processed"], 1)
        self.assertEqual(second["input_path"], "/task.json")
        self.assertEqual(second["spec_commit"], SPEC)
        self.assertEqual(second["job"], second["commit"])
        self.assertNotEqual(first, second["output_commit"])
        with self.assertRaises(PachError):
            self.pach.wait("master")

    def test_drift_blocks_publication(self):
        self.cluster.spec["transform"]["env"] = {"UNEXPECTED": "1"}
        with self.assertRaises(PachError):
            self.pach.publish({"id": 1})
        self.assertNotIn(("start", "commit"), self.cluster.commands)

    def test_evidence_is_a_fixed_single_owner_file(self):
        handle = self.pach.put_evidence("a10", b"hello")
        self.assertEqual(handle["repo"], "evidence-a10")
        self.assertEqual(handle["path"], "/report.md")
        self.assertEqual(self.pach.get_evidence("a10", handle["commit"]), b"hello")
        calls = len(self.cluster.commands)
        for owner in ("a0", "a11", "a10/", "a1"):
            with self.assertRaises(PachError):
                self.pach.get_evidence(owner, handle["commit"])
        with self.assertRaises(PachError):
            self.pach.wait(handle["commit"])
        self.assertEqual(len(self.cluster.commands), calls)
        self.assertNotIn(("wait", "job"), self.cluster.commands)
        self.cluster.files["evidence-a10@" + handle["commit"]] = ("/report.md", b"other")
        with self.assertRaises(PachError):
            self.pach.get_evidence("a10", handle["commit"])

    def test_size_content_and_cumulative_limits(self):
        calls = len(self.cluster.commands)
        for value in (b"", b"\xff", b"\x00x", b"x" * 16385, b"Bearer fake", b"api_key=example"):
            with self.subTest(value=value[:10]), self.assertRaises(PachError):
                self.pach.put_evidence("a1", value)
        for value in ({"token": "x"}, {"id": "x" * 32768}, {"bad": float("nan")}, {"k": (1,)}):
            with self.assertRaises(PachError):
                self.pach.publish(value)
        self.assertEqual(len(self.cluster.commands), calls)
        for _ in range(4):
            self.pach.put_evidence("a1", b"y" * 16384)
        with self.assertRaises(PachError):
            self.pach.put_evidence("a2", b"x")

    def test_lost_replies_reconcile_without_repeating_writes(self):
        for op in (("start", "commit"), ("put", "file"), ("finish", "commit")):
            with self.subTest(op=op):
                self.cluster.lose_reply = op
                calls = self.cluster.commands.count(op)
                result = self.pach.run({"operation": op[0]})
                self.assertEqual(result["output"], {"operation": op[0]})
                self.assertEqual(self.cluster.commands.count(op), calls + 1)

    def test_unknown_upload_does_not_finish_or_fork(self):
        def fail(*args, **kwargs):
            if args[:2] == ("put", "file"):
                raise PachError("ambiguous")
            if args[:2] == ("get", "file"):
                return b"old"
            return self.cluster(*args, **kwargs)

        self.pach._cmd = fail
        for _ in range(2):
            with self.assertRaises(PachError):
                self.pach.run({"id": 1})
        self.assertEqual(self.cluster.commands.count(("start", "commit")), 1)
        self.assertNotIn(("finish", "commit"), self.cluster.commands)

    def test_job_and_output_refusals(self):
        cid = self.pach.publish({"id": 1})
        for key, value in (("state", "JOB_FAILURE"), ("pipeline_version", "2"),
                           ("data_total", "0"), ("data_processed", "0"), ("data_recovered", "1"),
                           ("data_skipped", "1"), ("data_failed", "1"), ("job", {}),
                           ("output_commit", ref("tasks", cid)), ("details", {})):
            self.cluster.job_changes = {key: value}
            with self.subTest(key=key), self.assertRaises(PachError):
                self.pach.wait(cid)
        self.cluster.job_changes.clear()
        for changes in ({"finished": ""}, {"error": "invalid"}, {"direct_provenance": []},
                        {"direct_provenance": [ref("tasks", cid), ref("review-notes", cid, "spec")]}):
            self.cluster.output_changes = changes
            with self.subTest(changes=changes), self.assertRaises(PachError):
                self.pach.wait(cid)
        self.cluster.output_changes.clear()
        for name, data in (("/wrong", b'{"id":1}'), ("/task.json", b'{"id":2}')):
            self.cluster.files["review-notes@" + cid] = (name, data)
            with self.assertRaises(PachError):
                self.pach.wait(cid)

    def test_unexpected_extra_file_is_rejected(self):
        cid = self.pach.publish({"id": 1})

        def extra(*args, **kwargs):
            reply = self.cluster(*args, **kwargs)
            return reply + b"{}" if args[:2] == ("list", "file") else reply

        self.pach._cmd = extra
        with self.assertRaises(PachError):
            self.pach.wait(cid)


if __name__ == "__main__":
    unittest.main()
