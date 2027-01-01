"""Exercise the real adapter and controller with an in-memory authenticated pachctl."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import platform_chat_transform as transform
from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.platform_chat_pps import Graph
from pach_harness.platform_config import Settings
from test_chat_persistent import LivePachctl
from test_chat_pps import CID, NEXT, TID, inputs, raw, ref


TEAM = [dict(name="engineer", needs=[]), dict(name="reviewer", needs=["planner"]),
        dict(name="assistant", needs=["engineer", "reviewer"])]


class ConversationCLI(LivePachctl):
    def __init__(self):
        super().__init__()
        self.requests, self.head = [], {}

    def dispatch(self, verb, resource, *args, data):
        if (verb, resource) == ("list", "file"):
            key, directory = args[0].split(":")
            source, commit = key.split("@")
            return b"".join(raw(dict(file_type="FILE", file=dict(commit=ref(source, commit),
                                                                 path=path.split(":")[1])))
                            for path in self.files if path.startswith(key + ":" + directory + "/"))
        if (verb, resource) == ("list", "commit"):
            return b"\n".join(raw(row) for row in self.history if row["commit"]["repo"]["name"] == args[0])
        if (verb, resource) == ("start", "commit"):
            self.root = args[0].split("@")[0]
        return super().dispatch(verb, resource, *args, data=data)

    def poll(self, receipt):
        self.requests.append(receipt)
        return receipt["pipeline"] + " result · π\n"

    def complete(self, commit):
        self.head[self.root] = commit

        def run(name):
            if name not in self.pipelines or self.head.get(name) == commit:
                return
            info = self.pipelines[name]
            spec = json.loads(info["effective_spec_json"])
            mounts = inputs(spec)
            for m in mounts:
                run(m["repo"])
            if not any(self.head.get(m["repo"]) == commit and not m.get("propagationSpec") for m in mounts):
                return
            self.head[name] = commit
            parent_ids = [self.head[m["repo"]] for m in mounts]
            key = f"{name}@{commit}"
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "out").mkdir()
                env = dict(PACH_JOB_ID=commit, PACH_OUTPUT_COMMIT_ID=commit)
                provenance, actual = [info["spec_commit"]], []
                for m, cid in zip(mounts, parent_ids):
                    source, alias = m["repo"], m["name"]
                    provenance.append(ref(source, cid))
                    env[alias + "_COMMIT"] = cid
                    (root / alias).mkdir()
                    file = self.files.get(f"{source}@{cid}:/turn.json")
                    if file is None:  # An inactive parent emitted no file.
                        return
                    (root / alias / "turn.json").write_bytes(file)
                    pfs = dict(repo=source, repo_type="user", branch="master", project="pam-chat",
                               glob="/turn.json", name=alias, commit=commit)
                    if "propagationSpec" in m:
                        pfs["propagation_spec"] = m["propagationSpec"]
                    actual.append(dict(pfs=pfs))
                cmd = spec["transform"]["cmd"]
                self.assertions(cmd, name, len(mounts))
                with patch.dict(os.environ, env), patch.object(transform, "_poll", self.poll):
                    transform.run(name, cmd[-2], int(cmd[-1]), root)
                for f in (root / "out").rglob("*"):
                    if f.is_file():
                        self.files[key + ":/" + str(f.relative_to(root / "out"))] = f.read_bytes()
            self.jobs[key] = dict(job=dict(id=commit, pipeline=spec["pipeline"]), pipeline_version=info["version"],
                                  state="JOB_SUCCESS", data_processed="1", data_total="1", finished="done",
                                  output_commit=ref(name, commit), details=dict(
                                      input=actual[0] if len(actual) == 1 else dict(cross=actual)))
            self.commits[key] = dict(commit=ref(name, commit), finished="done", direct_provenance=provenance)

        for name in self.pipelines:
            run(name)

    @staticmethod
    def assertions(cmd, name, count):
        assert cmd[:5] == ["/usr/local/bin/python3", "-I", "-S", "-B", "-c"]
        assert cmd[-3] == name and cmd[-1] == str(count)
        assert cmd[5] == Path(transform.__file__).read_text()


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.cli = ConversationCLI()
        self.enterContext(patch("subprocess.run", side_effect=self.cli))

    def root(self, turn=TID):
        graph = Graph(self.pps, CID)
        graph.install_root()
        commit = graph.submit("planner", dict(turn=turn, message="synthetic request"))
        self.check(graph, "planner", commit)
        return graph

    def check(self, graph, name, commit):
        graph.verify(name, commit, graph.pipeline(name) + " result · π\n")

    def submit(self, turn, nodes):
        graph = self.root(turn)
        graph.install(nodes)
        commit = graph.submit("dispatch", dict(turn=turn, roles=[n["name"] for n in nodes]))
        with ThreadPoolExecutor(max_workers=4) as pool:
            checks = [pool.submit(self.check, graph, n["name"], commit) for n in nodes]
            for check in checks:
                check.result()
        return graph, commit

    def test_native_edges_frozen_pins_and_inactive_agents(self):
        graph, first = self.submit(TID, TEAM)
        self.assertEqual(len(self.cli.requests), 4)
        self.assertNotEqual(graph.markers["planner"]["commit"], first)
        for name in ("engineer", "reviewer"):
            plan, gate = inputs(graph.specs[name])
            self.assertEqual(plan["repo"], graph.pipeline("planner"))
            self.assertEqual(plan["propagationSpec"], {"never": True})
            self.assertEqual(gate["repo"], graph.repos["dispatch"])
        self.assertEqual({m["repo"] for m in inputs(graph.specs["assistant"])},
                         {graph.pipeline("engineer"), graph.pipeline("reviewer")})
        old = self.cli.files.copy()
        second, commit = self.submit(NEXT, [dict(name="assistant", needs=[])])
        self.assertEqual(self.cli.updates, [second.pipeline("assistant")])
        self.assertNotEqual(first, commit)
        self.assertEqual(len(self.cli.requests), 6)
        self.assertTrue(all(self.cli.files[k] == v for k, v in old.items()))
        self.assertEqual(self.cli.writes.count(("create", "repo")), 2)
        self.assertEqual(self.cli.writes.count(("create", "pipeline")), 4)
        self.assertEqual(len(self.cli.history), 4)
        with self.assertRaises(PipelineError):
            self.root(TID)
        self.assertEqual(len(self.cli.requests), 6)

    def test_reverse_dependencies_and_wide_assistant(self):
        def chain(a, b):
            return [dict(name=a, needs=[]), dict(name=b, needs=[a]), dict(name="assistant", needs=[b])]
        graph, _ = self.submit(TID, chain("writer", "editor"))
        self.submit(NEXT, chain("editor", "writer"))
        self.assertEqual(self.cli.updates, [graph.pipeline(r) for r in ("editor", "writer", "assistant")])
        roles = [f"analyst-{i}" for i in range(8)]
        third, _ = self.submit("e" * 32, [dict(name=n, needs=[]) for n in roles]
                               + [dict(name="assistant", needs=roles)])
        self.assertEqual(len(inputs(third.specs["assistant"])), 8)
        self.assertEqual(len(self.cli.requests), 18)

    def test_repeated_rounds_preserve_the_planner_and_reject_unverified_or_duplicate_rounds(self):
        graph = self.root()
        graph.install(TEAM)
        first = graph.submit("dispatch", dict(turn=TID, round_id=CID))
        with self.assertRaises(PipelineError):
            graph.install(TEAM)
        for n in TEAM:
            self.check(graph, n["name"], first)
        expanded = TEAM[:2] + [dict(name="editor", needs=["engineer", "reviewer"]),
                              dict(name="assistant", needs=["editor"])]
        graph.install(expanded)
        with self.assertRaises(PipelineError):
            graph.submit("dispatch", dict(turn=TID, round_id=CID))
        with self.assertRaises(PipelineError):
            graph.submit("dispatch", dict(turn=NEXT, round_id=NEXT))
        second = graph.submit("dispatch", dict(turn=TID, round_id=NEXT))
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.cli.history), 3)
        self.assertEqual(self.cli.history[-1]["description"], "Model dispatch " + NEXT)
        self.assertEqual(self.cli.updates, [graph.pipeline("assistant")])
        self.assertEqual({r["turn"] for r in self.cli.requests}, {TID})
        with self.assertRaises(PipelineError):
            self.check(graph, "reviewer", first)
        for n in expanded:
            self.check(graph, n["name"], second)
        with self.assertRaises(PipelineError):
            graph.install(TEAM)
        self.cli.pipelines[graph.pipeline("editor")]["version"] = "99"
        with self.assertRaises(PipelineError):
            graph.install(expanded)

    def test_artifact_publication_checks_name_set_exact_bytes_and_digest(self):
        graph = self.root()
        graph.install(TEAM)
        role = "engineer"
        pipeline = graph.pipeline(role)
        text = "test response"
        files = {"result.py": "print('π')\n", "empty.txt": "", "_run.log": "ok"}
        with patch.object(self.cli, "poll", return_value=dict(text=text, files=files)):
            commit = graph.submit("dispatch", dict(turn=TID))
        prefix = f"{pipeline}@{commit}:/"
        data = self.cli.files[prefix + "artifacts/result.py"]
        self.assertEqual(data, files["result.py"].encode())
        expected = sha256(data).hexdigest() + "  artifacts/result.py\n"
        self.assertIn(expected.encode(), self.cli.files[prefix + "digest.txt"])
        for key in ("artifacts/result.py", "artifacts/unexpected.txt", "digest.txt"):
            with patch.dict(self.cli.files, {prefix + key: b"tamper"}), self.assertRaises(PipelineError):
                graph.verify(role, commit, text, files)
        self.assertNotIn(role, graph.verified)
        graph.verify(role, commit, text, dict(reversed(list(files.items()))))

    def test_invalid_artifact_names_content_count_and_total(self):
        marker = dict(turn=TID, commit=CID)
        for files in [{"../escape": "bad"}, {"foo/bar": ""}, {"a\nb": "bad"}, {".": ""},
                      {"a" * 129: ""}, {"a": 1}, {str(i): "" for i in range(65)},
                      {"too.txt": "π" * (256 * 1024 + 1)}, {"bad.txt": "\ud800"}]:
            with self.assertRaises(ValueError):
                transform.files("planner", marker, "valid text", files)

    def test_only_known_old_source_is_upgraded_without_changing_other_fields(self):
        graph, _ = self.submit(TID, TEAM)
        pipe = graph.pipeline("planner")
        info = self.cli.pipelines[pipe]
        spec = json.loads(info["effective_spec_json"])
        source = 'HTTPConnection("pam-manager", 8081)'
        spec["transform"]["cmd"][5] = source
        with patch("pach_harness.platform_chat_pps._M08", sha256(source.encode()).hexdigest()):
            info["effective_spec_json"] = raw(dict(spec, description="foreign")).decode()
            with self.assertRaises(PipelineError):
                Graph(self.pps, CID).install_root()
            info["effective_spec_json"] = raw(spec).decode()
            new = self.root(NEXT)
        self.assertEqual(self.cli.updates, [pipe])
        self.assertEqual(new.pins["planner"][0], "2")

    def test_abort_fences_submissions_and_does_not_stop_a_different_job_version(self):
        graph = self.root()
        graph.install(TEAM)
        commit = graph.submit("dispatch", dict(turn=TID))
        key = graph.pipeline("engineer") + "@" + commit
        with patch.dict(self.cli.jobs[key], state="JOB_RUNNING", finished="", pipeline_version="2"):
            graph.abort()
        self.assertEqual(self.cli.stopped, [])
        with self.assertRaises(PipelineError):
            self.check(graph, "engineer", commit)
        new = self.root(NEXT)
        new.install(TEAM)
        new.abort()
        with self.assertRaises(PipelineError):
            new.submit("dispatch", dict(turn=NEXT))
        self.assertEqual(len(self.cli.history), 3)

    def test_changed_owner_or_command_and_cycles_rejected_before_write(self):
        graph, _ = self.submit(TID, TEAM)
        current = self.root(NEXT)
        name = graph.pipeline("reviewer")
        with patch.dict(self.cli.repos[name]["auth_info"], roles=["repoReader"]):
            with self.assertRaises(PipelineError):
                current.install(TEAM)
        spec = json.loads(self.cli.pipelines[name]["effective_spec_json"])
        spec["transform"]["cmd"] = ["other"]
        self.cli.pipelines[name]["effective_spec_json"] = raw(spec).decode()
        with self.assertRaises(PipelineError):
            current.install(TEAM)
        with self.assertRaises(PipelineError):
            current.install([dict(name="cycle", needs=["cycle"]), dict(name="assistant", needs=[])])
        self.assertEqual(self.cli.updates, [])

    def test_wrong_commit_parent_or_digest_cannot_verify(self):
        graph = self.root()
        graph.install(TEAM)
        commit = graph.submit("dispatch", dict(turn=TID))
        key = graph.pipeline("reviewer") + "@" + commit
        with patch.dict(self.cli.commits[key]["direct_provenance"][1], id=commit):
            with self.assertRaises(PipelineError):
                self.check(graph, "reviewer", commit)
        with patch.dict(self.cli.files, {key + ":/digest.txt": b"wrong"}):
            with self.assertRaises(PipelineError):
                self.check(graph, "reviewer", commit)
        self.assertNotIn("reviewer", graph.verified)
        with patch.dict(self.cli.jobs[key], state="JOB_RUNNING", finished=""):
            graph.abort()
        self.assertEqual(self.cli.stopped, [key])

    def test_ambiguous_submit_cannot_repeat(self):
        graph = Graph(self.pps, CID)
        graph.install_root()
        self.cli.lost = ("finish", "commit")
        with self.assertRaisesRegex(PipelineError, "Submission unconfirmed"):
            graph.submit("planner", dict(turn=TID))
        self.cli.lost = None
        with self.assertRaises(PipelineError):
            self.root()
        self.assertEqual(len(self.cli.history), 1)

    def test_bootstrap_stale_cross_and_inactive_jobs_never_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(PACH_OUTPUT_COMMIT_ID=NEXT, PACH_JOB_ID=NEXT, p0_COMMIT=CID, p1_COMMIT=CID)
            with patch.dict(os.environ, env), patch.object(transform, "_poll") as poll:
                transform.run("planner", "planner", 1, root)
                transform.run("writer", "gate", 2, root)
                os.environ["p1_COMMIT"] = NEXT
                for i, item in enumerate([dict(turn=CID, commit=CID, active=["planner"]),
                                          dict(turn=TID, commit=NEXT, active=["writer"], planner_commit=CID)]):
                    (root / f"p{i}").mkdir()
                    (root / f"p{i}" / "turn.json").write_bytes(transform.encode(item))
                transform.run("writer", "gate", 2, root)
                transform.run("unused", "gate", 2, root)
                poll.assert_not_called()

    def test_portable_identity_and_fixed_command(self):
        settings = Settings(portable=True, host="manager.example", project="reports", image="pinned",
                            selector={"pool": "workers"})
        with patch("pach_harness.platform_chat_pps.CONFIG", settings):
            with self.assertRaises(PipelineError):
                Graph(self.pps, CID)
            self.pps.project = settings.project
            graph = Graph(self.pps, CID)
            spec = graph._spec("assistant", [graph.pipeline("planner"), graph.repos["dispatch"]])
            self.assertEqual(spec["pipeline"]["project"], {"name": "reports"})
            self.assertEqual({p["project"] for p in inputs(spec)}, {"reports"})
            self.assertEqual(spec["schedulingSpec"]["nodeSelector"], settings.selector)
            self.assertEqual(spec["transform"]["image"], "pinned")
            self.assertIn('"manager.example"', spec["transform"]["cmd"][5])
            self.assertNotIn('"pam-manager"', spec["transform"]["cmd"][5])


if __name__ == "__main__":
    unittest.main()
