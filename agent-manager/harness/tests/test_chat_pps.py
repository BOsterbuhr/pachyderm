"""Offline native agent DAG checks with an in-memory pachctl. No external services."""
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

from pach_harness.chat_pps import ChatPPS, PipelineError, _spec, agent_names


CID, TID, NEXT = (v * 32 for v in "abc")
PROJECT = {"name": "pam-chat"}
PROMPT = "Synthetic 'quoted' input $VALUE\nsecond line"
TEAM = [("plan", "Coordinator", ["input"]), ("s1", "Analyst", ["plan"]),
        ("s2", "Reviewer", ["plan"]), ("answer", "Assistant", ["s1", "s2"])]
CODE = [("coder", "Python agent", ["input"]), ("sandbox", "Python sandbox", ["coder"]),
        ("answer", "Assistant", ["sandbox"])]


def packet(tid=TID, route=TEAM):
    nodes = [dict(id=f"{tid}:{key}", label=label, status="completed",
                  task="Compute", text=PROMPT if key == "input" else label + " result\nπ",
                  parents=[f"{tid}:{p}" for p in parents])
             for key, label, parents in [("input", "You", []), *route]]
    return dict(conversation_id=CID, turn_id=tid, mode="code" if route == CODE else "team",
                prompt=PROMPT, model="test", nodes=nodes)


def raw(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True).encode()


def ref(repo, cid, kind="user"):
    return dict(id=cid, repo=dict(project=PROJECT, name=repo, type=kind))


def inputs(spec):
    return [row["pfs"] for row in spec["input"].get("cross", [spec["input"]])]


class Pachctl:
    """Only support the expected commands, with distinct spec commits and a shared job ID."""

    def __init__(self):
        self.repos, self.pipelines, self.files, self.jobs, self.commits = {}, {}, {}, {}, {}
        self.history, self.writes, self.waited, self.previews = [], [], [], []
        self.lost = None

    def __call__(self, cmd, **kwargs):
        args = cmd[2:-2]
        result = self.dispatch(*args, data=kwargs["input"])
        if self.lost == tuple(args[:2]) and "--dry-run" not in args:
            raise subprocess.CalledProcessError(1, ["private"], stderr=b"private")
        return subprocess.CompletedProcess(cmd, 0, result)

    def register(self, name, description):
        self.repos[name] = dict(repo=ref(name, "")["repo"], auth_info=dict(roles=["repoOwner"]),
                                description=description)

    def dispatch(self, verb, resource, *args, data):
        if verb in ("create", "start", "put", "finish") and "--dry-run" not in args:
            self.writes.append((verb, resource))
        if (verb, resource) == ("list", "repo"):
            return b"\n".join(map(raw, self.repos.values()))
        if (verb, resource) == ("create", "repo"):
            self.register(args[0], args[args.index("--description") + 1])
            self.root = args[0]
            return b""
        if (verb, resource) == ("create", "pipeline"):
            spec = json.loads(data)
            if "--dry-run" in args:
                self.previews.append(data)
                return data
            name = spec["pipeline"]["name"]
            self.register(name, spec["description"])
            self.pipelines[name] = dict(pipeline=spec["pipeline"], version="1", type="PIPELINE_TYPE_TRANSFORM",
                                        spec_commit=ref(name, sha256(name.encode()).hexdigest()[:32], "spec"),
                                        effective_spec_json=data.decode())
            return b""
        if (verb, resource) == ("inspect", "pipeline"):
            return raw(self.pipelines[args[0]])
        if (verb, resource) == ("list", "commit"):
            return b"\n".join(map(raw, self.history))
        if (verb, resource) == ("start", "commit"):
            commit = f"{len(self.history) + 1:032x}"
            self.history.append(dict(commit=ref(self.root, commit), description=args[args.index("--message") + 1]))
            return commit.encode() + b"\n"
        if (verb, resource) == ("put", "file"):
            self.files[args[0]] = data
            return b""
        if (verb, resource) == ("get", "file"):
            return self.files[args[0]]
        if (verb, resource) == ("finish", "commit"):
            self.history[-1]["finished"] = "done"
            self.commits[args[0]] = self.history[-1]
            self.complete(args[0].split("@")[1])
            return b""
        if (verb, resource) == ("wait", "commit"):
            return raw(self.commits[args[0]])
        if (verb, resource) == ("wait", "job"):
            self.waited.append(args[0])
            return raw(self.jobs[args[0]])
        raise AssertionError((verb, resource, args))

    def complete(self, cid):
        bundle = self.files[f"{self.root}@{cid}:/agents.jsonl"]
        lines = bundle.splitlines(keepends=True)
        for name, info in self.pipelines.items():
            spec = json.loads(info["effective_spec_json"])
            sources = inputs(spec)
            command = spec["transform"]["cmd"][-1]
            i = int(re.search(r"sed -n '(\d+)p'", command)[1]) - 1
            parents = [ref(p["repo"], cid) for p in sources]
            key = name + "@" + cid
            self.commits[key] = dict(commit=ref(name, cid), finished="done",
                                     direct_provenance=[info["spec_commit"], *reversed(parents)])
            mounts = [dict(pfs=dict(name=p["name"], repo=p["repo"], project="pam-chat", repo_type="user",
                                    glob="/agents.jsonl", branch="master", commit=cid)) for p in sources]
            actual = mounts[0] if len(mounts) == 1 else dict(cross=mounts)
            self.jobs[key] = dict(job=dict(id=cid, pipeline=info["pipeline"]), details=dict(input=actual),
                                  state="JOB_SUCCESS", finished="done", pipeline_version="1",
                                  data_total="1", data_processed="1", output_commit=ref(name, cid))
            self.files[key + ":/agents.jsonl"] = bundle
            self.files[key + ":/agent.json"] = lines[i]
            # Mirror the worker's fourth double-quote field, including the field-order requirement.
            body = b64decode(lines[i].split(b'"')[3], validate=True)
            self.files[key + ":/output.txt"] = body
            self.files[key + ":/digest.txt"] = (sha256(lines[i]).hexdigest() + "  agent.json\n" +
                                               sha256(bundle).hexdigest() + "  agents.jsonl\n" +
                                               sha256(body).hexdigest() + "  output.txt\n").encode()


class ChatPPSTests(unittest.TestCase):
    def setUp(self):
        self.client = ChatPPS(Path("/bin/pachctl"), Path("/private/config"))
        self.cli = Pachctl()
        self.run = self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.events = []

    def publish(self, tid=TID, route=TEAM):
        self.events.clear()
        return self.client.publish(CID, tid, raw(packet(tid, route)),
                                   lambda msg, info: self.events.append((msg, deepcopy(info))))["agents"]

    def test_pipeline_per_agent_with_native_fan_out_and_fan_in(self):
        outputs = self.publish()
        names = agent_names(CID, packet()["nodes"])
        self.assertEqual(set(outputs), {"plan", "s1", "s2", "answer"})
        self.assertEqual(set(names.values()), set(self.cli.pipelines))
        self.assertEqual(len(self.cli.pipelines), 4)
        commit = self.cli.history[0]["commit"]["id"]
        self.assertEqual(self.cli.files[f"{self.cli.root}@{commit}:/turn.json"], raw(packet()))
        for key, role, parents in TEAM:
            name = names[key]
            self.assertRegex(name, rf"^{role.lower()}-{CID[:8]}-[a-f0-9]{{10}}$")
            self.assertEqual(outputs[key], dict(project="pam-chat", repo=name, pipeline=name, path="/agent.json",
                                                commit=commit, job=commit, verified=True))
            spec = json.loads(self.cli.pipelines[name]["effective_spec_json"])
            self.assertIn(spec, [json.loads(data) for data in self.cli.previews])
            self.assertEqual([row["repo"] for row in inputs(spec)],
                             [self.cli.root if p == "input" else names[p] for p in parents])
            self.assertEqual([row["name"] for row in inputs(spec)], [f"p{i}" for i in range(len(parents))])
            self.assertTrue(all(row["glob"] == "/agents.jsonl" and row["branch"] == "master"
                                and row["project"] == "pam-chat" for row in inputs(spec)))
            self.assertTrue(spec["autoscaling"])
            self.assertEqual(spec["reprocessSpec"], "every_job")
            self.assertIn("@sha256:", spec["transform"]["image"])
            self.assertNotIn(b"Synthetic", raw(spec))
            self.assertIn("base64 -d > output.txt", spec["transform"]["cmd"][-1])
            self.assertIn("sha256sum agent.json agents.jsonl output.txt", spec["transform"]["cmd"][-1])
            self.assertIn(f"{name}@{commit}", self.cli.waited)
            self.assertIn(role + " result", self.cli.files[f"{name}@{commit}:/agent.json"].decode())
            self.assertEqual(self.cli.files[f"{name}@{commit}:/output.txt"], (role + " result\nπ").encode())
        self.assertEqual(self.events[0][1], {})
        initial = next(info["agents"] for _, info in self.events if info)
        self.assertTrue(all("commit" not in link and not link["verified"] for link in initial.values()))
        self.assertEqual(self.events[-1][1], {"agents": outputs})
        self.assertIn("Verified", self.events[-1][0])
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)
        self.assertEqual(self.cli.writes.count(("finish", "commit")), 1)
        for call in self.run.call_args_list:
            self.assertEqual(call.args[0][-2:], ["--project", "pam-chat"])
            self.assertEqual(set(call.kwargs["env"]), {"HOME", "PACH_CONFIG"})
            self.assertNotIn(PROMPT, " ".join(call.args[0]))

    def test_raw_output_preserves_original_text_bytes_and_whitespace(self):
        source = packet(route=CODE)
        for node, value in zip(source["nodes"][1:], ('print("☃")\n', "stdout\n☃\n", "  こ\t\r\nπ = 3.14  ")):
            node["text"] = value
        outputs = self.client.publish(CID, TID, raw(source), lambda *_: None)["agents"]
        for node in source["nodes"][1:]:
            link = outputs[node["id"].split(":")[1]]
            key = link["repo"] + "@" + link["commit"]
            expected = node["text"].encode("utf-8")
            files = self.cli.files
            self.assertEqual(files[key + ":/output.txt"], expected)
            self.assertEqual(files[key + ":/digest.txt"].splitlines()[-1],
                             sha256(expected).hexdigest().encode() + b"  output.txt")
            self.assertEqual(json.loads(files[key + ":/agent.json"])["node"], node)
            self.assertEqual(next(iter(json.loads(files[key + ":/agent.json"]))), "body_b64")

    def test_matching_routes_reuse_resources_and_repeated_turn_only_verifies(self):
        first = self.publish()
        self.cli.writes.clear()
        self.assertEqual(first, self.publish())
        self.assertEqual(self.cli.writes, [])
        second = self.publish(NEXT)
        self.assertEqual([p["pipeline"] for p in first.values()], [p["pipeline"] for p in second.values()])
        self.assertNotEqual(first["plan"]["job"], second["plan"]["job"])
        self.assertEqual(self.cli.writes.count(("start", "commit")), 1)
        self.assertNotIn(("create", "pipeline"), self.cli.writes)
        self.assertNotIn(("create", "repo"), self.cli.writes)

    def test_malformed_scope_and_untrusted_data_never_reach_cli(self):
        body = raw(packet())
        for cid, tid, payload in (("a/../b", TID, body), (CID, "", body), (CID, NEXT, body), (NEXT, TID, body),
                                  (CID, TID, b"x"), (CID, TID, b"[]"), (CID, TID, b'{"a":1,"a":2}'),
                                  (CID, TID, b"\xff"), (CID, TID, b"x" * 1048577)):
            with self.assertRaises(PipelineError):
                self.client.publish(cid, tid, payload, lambda *_: None)
        for changes in (dict(label="../agent"), dict(id="s1"), dict(id=TID + ":plan"), dict(parents=[TID + ":answer"]),
                        dict(parents=[NEXT + ":plan"]), dict(parents=[TID + ":plan"] * 2)):
            bad = packet()
            bad["nodes"][2].update(changes)
            with self.subTest(changes=changes), self.assertRaises(PipelineError):
                self.client.publish(CID, TID, raw(bad), lambda *_: None)
        self.run.assert_not_called()

    def test_graph_identity_uses_roles_and_edges_not_turn_id_or_specialist_order(self):
        first = self.publish()
        self.cli.writes.clear()
        reordered = [TEAM[0], ("s1", "Reviewer", ["plan"]), ("s2", "Analyst", ["plan"]), TEAM[3]]
        second = self.publish(NEXT, reordered)
        self.assertEqual(second["s1"]["pipeline"], first["s2"]["pipeline"])
        self.assertEqual(second["s2"]["pipeline"], first["s1"]["pipeline"])
        self.assertEqual(second["answer"]["pipeline"], first["answer"]["pipeline"])
        self.assertNotIn(("create", "pipeline"), self.cli.writes)
        other = agent_names(CID, packet(route=[*TEAM[:2], ("answer", "Assistant", ["s1"])])["nodes"])
        self.assertTrue(set(other.values()).isdisjoint(self.cli.pipelines))
        foreign = agent_names(CID[:-1] + "e", packet()["nodes"])
        self.assertTrue(set(foreign.values()).isdisjoint(self.cli.pipelines))

    def test_python_and_sandbox_have_distinct_native_outputs(self):
        outputs = self.publish(route=CODE)
        expected = {"coder": "python", "sandbox": "sandbox", "answer": "assistant"}
        self.assertEqual(set(outputs), set(expected))
        parent = self.cli.root
        for key, role in expected.items():
            name = outputs[key]["pipeline"]
            self.assertTrue(name.startswith(role + "-"))
            spec = json.loads(self.cli.pipelines[name]["effective_spec_json"])
            self.assertEqual(inputs(spec)[0]["repo"], parent)
            parent = name

    def test_collisions_partial_installation_drift_and_unfinished_work_block_writes(self):
        names = self.publish()
        self.cli.writes.clear()
        name = names["s1"]["pipeline"]
        repo, info = self.cli.repos[self.cli.root], self.cli.pipelines[name]
        for target, change in [
            (repo, dict(description="different conversation")),
            (self.cli.repos[name], dict(auth_info=dict(roles=["repoReader"]))),
            (info, dict(stopped=True)), (info, dict(version="2")), (info, dict(effective_spec_json="{}")),
            (info, dict(spec_commit=ref(name, "9" * 32, "spec"))),
            (self.cli.history[0], dict(finished=None)),
            (self.cli.history[0], dict(description=f"Harness turn {TID} {'0' * 32}")),
        ]:
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(PipelineError):
                self.publish(NEXT)
        with patch.dict(self.cli.repos), self.assertRaises(PipelineError):
            del self.cli.repos[name]
            self.publish(NEXT)
        self.cli.history.append(self.cli.history[0])
        with self.assertRaises(PipelineError):
            self.publish()
        with patch.object(self.client, "_call", return_value=b"not-json") as call, self.assertRaises(PipelineError):
            self.publish()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.cli.writes, [])

    def test_do_not_expose_links_before_all_pipeline_ownership_and_specs_are_checked(self):
        self.cli.lost = ("create", "pipeline")
        with self.assertRaises(PipelineError):
            self.publish()
        self.assertEqual(len(self.cli.pipelines), 1)
        self.assertTrue(all(info == {} for _, info in self.events))
        self.cli.lost = None
        with self.assertRaises(PipelineError):
            self.publish()
        self.assertTrue(all(info == {} for _, info in self.events))
        self.assertEqual(self.cli.history, [])

        self.cli = Pachctl()
        self.run.side_effect = self.cli
        last = self.publish()["answer"]["pipeline"]
        for target, change in [(self.cli.repos[last], dict(auth_info=dict(roles=["repoReader"]))),
                               (self.cli.pipelines[last], dict(effective_spec_json="{}"))]:
            with patch.dict(target, change), self.assertRaises(PipelineError):
                self.publish(NEXT)
            self.assertTrue(all(info == {} for _, info in self.events))

    def test_mismatched_pipeline_defaults_never_create_a_pipeline(self):
        with patch.object(self.client, "_call", side_effect=[b"", b"", b"{}"]) as call:
            with self.assertRaises(PipelineError):
                self.publish()
        self.assertIn("--dry-run", call.call_args.args)

    def test_reject_cross_job_wrong_input_and_incomplete_lineage_in_shared_commit_set(self):
        names = self.publish()
        self.cli.writes.clear()
        commit = names["answer"]["commit"]
        name = names["answer"]["pipeline"]
        key = name + "@" + commit
        job = self.cli.jobs[key]
        parents = self.cli.commits[key]["direct_provenance"]
        other = names["s2"]["pipeline"]
        for target, change in [
            (self.cli.history[0], dict(error="failed")),
            (job, dict(job=self.cli.jobs[other + "@" + commit]["job"])),
            (job, dict(pipeline_version="2")), (job, dict(state="JOB_FAILURE")),
            (job, dict(output_commit=ref(other, commit))),
            (job, dict(data_processed="0", data_recovered="1")), (job, dict(data_total="2")),
            (job["details"]["input"]["cross"][1]["pfs"], dict(branch="other")),
            (job["details"]["input"]["cross"][0]["pfs"], dict(commit="0" * 32)),
            (self.cli.commits[key], dict(finished=None)),
            (self.cli.commits[key], dict(direct_provenance=parents[:-1])),
            (self.cli.commits[key], dict(direct_provenance=[parents[0], parents[1], parents[1]])),
            (parents[0], dict(id="1" * 32)), (parents[-1], dict(id="1" * 32)),
        ]:
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(PipelineError):
                self.publish()
        self.assertEqual(self.cli.writes, [])

    def test_reject_swapped_agent_outputs_wrong_bytes_or_digest(self):
        names = self.publish()
        self.cli.writes.clear()
        commit = names["s1"]["commit"]
        key = names["s1"]["pipeline"] + "@" + commit
        other = names["s2"]["pipeline"] + "@" + commit
        source = self.cli.root + "@" + commit
        files = self.cli.files
        for path, value in [(source + ":/turn.json", b"changed"), (source + ":/agents.jsonl", b"changed"),
                            (key + ":/agent.json", files[other + ":/agent.json"]),
                            (key + ":/output.txt", files[other + ":/output.txt"]),
                            (key + ":/output.txt", files[key + ":/output.txt"] + b"\n"),
                            (key + ":/digest.txt", b"".join(files[key + ":/digest.txt"].splitlines(True)[:2])),
                            (key + ":/digest.txt", files[other + ":/digest.txt"])]:
            with self.subTest(path=path), patch.dict(files, {path: value}):
                with self.assertRaisesRegex(PipelineError, commit):
                    self.publish()
                self.assertTrue(all(not info["agents"]["s1"]["verified"] for _, info in self.events if info))
        # A matching digest of the wrong text must still fail the original-byte comparison.
        forged = b"other result"
        digest = (b"".join(files[key + ":/digest.txt"].splitlines(True)[:2]) +
                  sha256(forged).hexdigest().encode() + b"  output.txt\n")
        with patch.dict(files, {key + ":/output.txt": forged, key + ":/digest.txt": digest}):
            with self.assertRaisesRegex(PipelineError, commit):
                self.publish()
        self.assertEqual(self.cli.writes, [])

    def test_lost_mutation_response_does_not_retry_or_surface_diagnostics(self):
        for verb, kind in (("start", "commit"), ("put", "file"), ("finish", "commit")):
            with self.subTest(verb=verb):
                self.cli = Pachctl()
                self.run.side_effect = self.cli
                self.cli.lost = (verb, kind)
                with self.assertRaisesRegex(PipelineError, TID) as error:
                    self.publish()
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(self.cli.writes.count((verb, kind)), 1)
                self.cli.lost = None
                self.cli.writes.clear()
                if verb == "finish":
                    self.assertTrue(self.publish()["answer"]["verified"])
                else:
                    with self.assertRaises(PipelineError):
                        self.publish()
                self.assertEqual(self.cli.writes, [])

    def test_backfill_checks_old_aggregate_input_job_output_and_digest_without_writes(self):
        spec, commit, revision = _spec(CID), "e" * 32, "f" * 32
        name = "run-" + CID[:16]
        repo = "in-" + CID[:16]
        source, output = repo + "@" + commit, name + "@" + commit
        metadata = dict(pipeline=spec["pipeline"], version="1", type="PIPELINE_TYPE_TRANSFORM",
                        spec_commit=ref(name, revision, "spec"), effective_spec_json=json.dumps(spec))
        self.cli.pipelines[name] = metadata
        self.cli.history.append(dict(commit=ref(repo, commit), finished="done",
                                     description=f"Harness turn {TID} {revision}"))
        self.cli.commits[source] = self.cli.history[0]
        self.cli.commits[output] = dict(commit=ref(name, commit), finished="done",
                                        direct_provenance=[metadata["spec_commit"], ref(repo, commit)])
        pfs = dict(name="turns", repo=repo, project="pam-chat", repo_type="user",
                   glob="/turn.json", branch="master", commit=commit)
        self.cli.jobs[output] = dict(job=dict(id=commit, pipeline=spec["pipeline"]), details=dict(input=dict(pfs=pfs)),
                                     state="JOB_SUCCESS", finished="done", pipeline_version="1",
                                     data_total="1", data_processed="1", output_commit=ref(name, commit))
        payload = raw(packet())
        files = self.cli.files
        files[source + ":/turn.json"] = files[output + ":/turn.json"] = payload
        files[output + ":/digest.txt"] = (sha256(payload).hexdigest() + "  turn.json\n").encode()
        self.assertEqual(self.client.legacy_turn(CID, TID, commit), payload)
        for path in files.copy():
            with patch.dict(files, {path: b"changed"}), self.assertRaises(PipelineError):
                self.client.legacy_turn(CID, TID, commit)
        with self.assertRaises(PipelineError):
            self.client.legacy_turn(CID, NEXT, commit)
        self.assertEqual(self.cli.writes, [])
