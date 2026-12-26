"""Offline conversation history, fan-in and failure checks."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from pach_harness.chat_adapter import encode
from pach_harness.chat_graph import live_name
from pach_harness.chat_persistent import Persistent
from pach_harness.chat_pps import ChatPPS, PipelineError
from test_chat_pps import CID, NEXT, TID, Pachctl, inputs, raw, ref


TEAM = ["coordinator", "reviewer", "analyst", "assistant"]
CODE = ["python", "sandbox", "assistant"]


def packet(tid, active):
    return dict(id=CID, turn_id=tid, active=active, outputs={}, prompt="Synthetic $input\nΠ")


def node(tid, role):
    return dict(id=tid + ":" + role, text=role + "\nπ\n", status="completed")


class LivePachctl(Pachctl):
    """Simulate jobs from actual pipeline dependencies, including inactive transforms."""

    def __init__(self):
        super().__init__()
        self.updates, self.stopped = [], []

    def dispatch(self, verb, resource, *args, data):
        if resource == "pipeline" and "--dry-run" in args:
            preview = json.loads(data)
            if preview["autoscaling"] is False:
                del preview["autoscaling"]
            if verb == "update":
                preview["update"] = True
            return raw(preview)
        if verb == "update" and resource == "pipeline":
            assert "--reprocess" not in args
            spec = json.loads(data)
            name = spec["pipeline"]["name"]
            info = self.pipelines[name]
            self.updates.append(name)
            version = str(int(info["version"]) + 1)
            revision = sha256((name + version).encode()).hexdigest()[:32]
            info.update(version=version, effective_spec_json=data.decode(), spec_commit=ref(name, revision, "spec"))
            return b""
        if resource == "job":
            if verb == "inspect":
                return raw(self.jobs[args[0]])
            if verb == "stop":
                self.stopped.append(args[0])
                return b""
        return super().dispatch(verb, resource, *args, data=data)

    def complete(self, commit):
        def run(name):
            key = name + "@" + commit
            if key + ":/turn.json" in self.files:
                return json.loads(self.files[key + ":/turn.json"])
            info = self.pipelines[name]
            spec = json.loads(info["effective_spec_json"])
            assert type(spec["autoscaling"]) is bool
            role = spec["transform"]["cmd"][-2]
            sources = inputs(spec)
            packets = [run(p["repo"]) for p in sources]
            turn = deepcopy(packets[0])
            for incoming in packets[1:]:
                turn["outputs"].update(incoming["outputs"])
            if role in turn["active"]:
                record = node(turn["turn_id"], role)
                turn["outputs"][role] = record
                files = {"agent.json": encode(record), "turn.json": encode(turn), "output.txt": record["text"].encode()}
                digest = "".join(sha256(data).hexdigest() + "  " + filename + "\n" for filename, data in files.items())
                files["digest.txt"] = digest.encode()
                self.files.update({key + ":/" + filename: data for filename, data in files.items()})
            self.files[key + ":/turn.json"] = encode(turn)
            mounts = [dict(pfs=dict(name=p["name"], repo=p["repo"], project=p["project"], repo_type="user",
                                    glob=p["glob"], branch="master", commit=commit)) for p in sources]
            actual = mounts[0] if len(mounts) == 1 else dict(cross=mounts)
            info["last_job_state"] = "JOB_SUCCESS"
            self.jobs[key] = dict(job=dict(id=commit, pipeline=info["pipeline"]), details=dict(input=actual),
                                  state="JOB_SUCCESS", finished="done", pipeline_version=info["version"],
                                  data_total="1", data_processed="1", output_commit=ref(name, commit))
            parents = [ref(p["repo"], commit) for p in sources]
            self.commits[key] = dict(commit=ref(name, commit), finished="done",
                                     direct_provenance=[info["spec_commit"], *parents])
            return turn
        for pipeline in self.pipelines:
            run(pipeline)


class PersistentTests(unittest.TestCase):
    def setUp(self):
        self.p = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.cli = LivePachctl()
        runner = patch("subprocess.run", side_effect=self.cli)
        runner.start()
        self.addCleanup(runner.stop)

    def submit(self, tid, active):
        turn = packet(tid, active)
        handle = Persistent(self.p)
        self.assertEqual(handle.start(turn, lambda: None), turn["commit"])
        for role in active:
            handle.verify(role, node(tid, role))
        handle.finish()
        return handle

    def test_reuse_expansion_inactive_roles_and_immutable_history(self):
        first = self.submit(TID, ["assistant"])
        previous = self.cli.files.copy()
        second = self.submit(NEXT, TEAM)
        third = self.submit("d" * 32, CODE)
        self.cli.waited.clear()
        fourth = self.submit("e" * 32, ["assistant"])
        self.assertEqual(len({first.commit, second.commit, third.commit, fourth.commit}), 4)
        self.assertEqual(self.cli.writes.count(("create", "repo")), 1)
        self.assertEqual(self.cli.writes.count(("create", "pipeline")), 6)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 4)
        self.assertEqual(self.cli.writes.count(("put", "file")), 4)
        self.assertEqual(self.cli.writes.count(("finish", "commit")), 4)
        self.assertEqual(self.cli.updates, [live_name(CID, "assistant")] * 2)
        self.assertEqual(fourth.pins["assistant"][0], "3")
        self.assertEqual(fourth.pins, third.pins)
        self.assertFalse(any(s.get("autoscaling") for s in fourth.specs.values()))
        self.assertEqual(len(self.cli.waited), 6)
        self.assertEqual([p["repo"] for p in inputs(third.specs["python"])],
                         [live_name(CID, r) for r in ["analyst", "reviewer"]])
        self.assertEqual(inputs(third.specs["assistant"])[0]["repo"], live_name(CID, "sandbox"))
        self.assertTrue(all(self.cli.files[k] == v for k, v in previous.items()))

    def test_parallel_growth_only_updates_next_layer(self):
        self.submit(TID, TEAM)
        self.submit(NEXT, CODE)
        result = self.submit("d" * 32, ["coordinator", "writer", "assistant"])
        self.assertEqual(self.cli.updates[-1], live_name(CID, "python"))
        self.assertEqual(len(inputs(result.specs["python"])), 3)
        self.assertEqual(result.pins["assistant"][0], "2")
        self.assertEqual([r for r, s in result.specs.items() if s.get("autoscaling")], ["writer"])
        self.assertEqual(self.submit("e" * 32, ["assistant"]).pins, result.pins)

    def test_remaining_resident_slots_are_project_wide_and_deterministic(self):
        other = "f" * 32
        for role in [*TEAM, "in"]:
            self.cli.register(live_name(other, role), "")
        for name in ("run-" + other[:16], "analyst-ffffffff-0123456789", "other-ffffffff-0123456789ab"):
            self.cli.register(name, "")
        first = self.submit(TID, TEAM)
        residents = [r for r, s in first.specs.items() if not s.get("autoscaling")]
        self.assertEqual(residents, ["coordinator", "analyst"])
        second = self.submit(NEXT, CODE)
        self.assertEqual(self.cli.updates, [live_name(CID, "assistant")])
        for role, worker in second.specs.items():
            standby = role not in residents
            self.assertIs(worker.get("autoscaling", False), standby)
            for key in ("resourceRequests", "sidecarResourceRequests"):
                self.assertEqual(worker[key]["cpu"], 0.008 if standby else 0.015)
                self.assertEqual(worker[key]["memory"], "64Mi" if standby else "128Mi")
        self.assertEqual(self.submit("d" * 32, ["assistant"]).pins, second.pins)

    def test_full_resident_pool_accepts_only_exact_standby_spec(self):
        for role in [*TEAM, "python", "sandbox"]:
            self.cli.register(live_name("f" * 32, role), "")
        self.assertTrue(self.submit(TID, ["assistant"]).specs["assistant"]["autoscaling"])
        pipeline = self.cli.pipelines[live_name(CID, "assistant")]
        for field, change in [("transform", {"cmd": ["different"]}),
                              ("sidecarResourceRequests", {"memory": "128Mi"})]:
            modified = json.loads(pipeline["effective_spec_json"])
            modified[field].update(change)
            with patch.dict(pipeline, effective_spec_json=json.dumps(modified)), self.assertRaises(PipelineError):
                self.submit(NEXT, TEAM)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)
        self.assertEqual(self.cli.updates, [])

    def test_bad_update_defaults_leave_existing_graph_untouched(self):
        self.submit(TID, ["assistant"])
        dispatch = self.cli.dispatch

        def preview(verb, resource, *args, data):
            reply = dispatch(verb, resource, *args, data=data)
            if verb == "update" and "--dry-run" in args:
                return raw(dict(json.loads(reply), autoscaling=True))
            return reply

        before = self.cli.writes.copy()
        with patch.object(self.cli, "dispatch", preview), self.assertRaisesRegex(PipelineError, "defaults"):
            self.submit(NEXT, TEAM)
        self.assertEqual(self.cli.writes, before)
        self.assertEqual(self.cli.updates, [])

    def test_duplicate_turn_blocked_before_any_graph_mutation(self):
        self.submit(TID, ["assistant"])
        self.submit(NEXT, CODE)
        before = self.cli.writes.copy(), self.cli.updates.copy()
        with self.assertRaisesRegex(PipelineError, "already submitted"):
            self.submit(TID, TEAM)
        self.assertEqual(before, (self.cli.writes, self.cli.updates))

    def test_unconfirmed_upload_is_never_retried(self):
        self.cli.lost = ("put", "file")
        with self.assertRaisesRegex(PipelineError, "unconfirmed"):
            self.submit(TID, TEAM)
        self.cli.lost = None
        with self.assertRaisesRegex(PipelineError, "unfinished"):
            self.submit(NEXT, CODE)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)

    def test_preflight_rejects_running_or_modified_pipeline_and_unowned_repo(self):
        self.submit(TID, ["assistant"])
        name = live_name(CID, "assistant")
        pipeline = self.cli.pipelines[name]
        before = self.cli.writes.copy()
        changed = json.loads(pipeline["effective_spec_json"])
        changed["autoscaling"] = True
        for target, changes in [(pipeline, dict(last_job_state="JOB_RUNNING")),
                                (pipeline, dict(effective_spec_json=json.dumps(changed))),
                                (self.cli.repos[name], dict(auth_info={"roles": []})),
                                (self.cli.repos[self.cli.root], dict(description="unrelated"))]:
            with self.subTest(changes=list(changes)), patch.dict(target, changes), self.assertRaises(PipelineError):
                self.submit(NEXT, TEAM)
        self.assertEqual(self.cli.writes, before)
        self.assertEqual(self.cli.updates, [])

    def test_verify_rejects_wrong_version_provenance_or_bytes(self):
        turn = Persistent(self.p)
        commit = turn.start(packet(TID, ["assistant"]), lambda: None)
        name = live_name(CID, "assistant")
        key = name + "@" + commit
        for target, changes in [(self.cli.jobs[key], dict(pipeline_version="2")),
                                (self.cli.pipelines[name], dict(version="2")),
                                (self.cli.commits[key], dict(direct_provenance=[])),
                                *((self.cli.files, {key + ":/" + path: b"wrong"})
                                  for path in ("agent.json", "turn.json", "output.txt", "digest.txt"))]:
            with self.subTest(changes=list(changes)), patch.dict(target, changes), self.assertRaises(PipelineError):
                turn.verify("assistant", node(TID, "assistant"))
        turn.verify("assistant", node(TID, "assistant"))
        turn.finish()

    def test_finish_checks_inactive_jobs(self):
        self.submit(TID, TEAM)
        turn = Persistent(self.p)
        commit = turn.start(packet(NEXT, ["assistant"]), lambda: None)
        turn.verify("assistant", node(NEXT, "assistant"))
        self.cli.jobs[live_name(CID, "reviewer") + "@" + commit]["state"] = "JOB_FAILURE"
        with self.assertRaises(PipelineError):
            turn.finish()

    def test_abort_stops_only_unfinished_jobs_in_this_turn(self):
        turn = Persistent(self.p)
        commit = turn.start(packet(TID, TEAM), lambda: None)
        analyst = live_name(CID, "analyst") + "@" + commit
        self.cli.jobs[analyst].update(state="JOB_RUNNING", finished=None)
        reviewer = live_name(CID, "reviewer") + "@" + commit
        self.cli.jobs[reviewer].update(state="JOB_RUNNING", finished=None, pipeline_version="99")
        turn.abort()
        self.assertEqual(self.cli.stopped, [analyst])
