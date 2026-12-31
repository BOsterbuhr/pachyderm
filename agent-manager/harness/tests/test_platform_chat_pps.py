"""Exercise the real adapter and controller with an in-memory authenticated pachctl."""
from concurrent.futures import ThreadPoolExecutor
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
                for f in (root / "out").iterdir():
                    self.files[key + ":/" + f.name] = f.read_bytes()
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
