"""Synthetic in-memory transitions for the Manager transaction boundary."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Lock
import unittest

from pach_harness.platform_model import CLIENT, HUMAN, Rejected, advance, agent, apply, seed


def step(name, target="profile", *parents, **fields):
    return dict(name=name, agent=target, needs=list(parents), **fields)


def finish(node, text="sample"):
    node.update(status="completed", verified=True, commit="a" * 32, text=text)


class ManagerModelTest(unittest.TestCase):
    def setUp(self):
        self.state = seed()
        for item in self.state["agents"]:
            self.deploy(item)

    def deploy(self, item):
        pipeline = f'agent-{item["name"]}-v{item["revision"]}'
        item.update(status="deployed", pin=dict(pipeline=pipeline, repo="in-" + pipeline,
                                               spec_commit="b" * 32, version="1"))

    def command(self, action, actor=HUMAN, **args):
        return apply(self.state, actor, action, args)

    def rejected(self, *args, **kwargs):
        before = deepcopy(self.state)
        with self.assertRaises(Rejected):
            self.command(*args, **kwargs)
        self.assertEqual(before, self.state)

    def submit(self, *steps, request="turn1", **options):
        if steps:
            options["steps"] = list(steps)
        return self.command("run", conversation="session", request_id=request, message="sample", **options)

    def create(self, name="custom", kind="planner", **options):
        item = self.command("create_agent", name=name, kind=kind, **options)
        self.assertEqual("draft", item["status"])
        current = self.command("deploy_agent", name=name, revision=item["revision"])
        self.assertEqual("deploying", current["status"])
        self.deploy(current)
        return current

    def test_catalog_and_immutable_revisions(self):
        items = self.command("list_agents")["agents"]
        self.assertEqual(8, len(items))
        self.assertEqual(3, sum(a["model"] == "llama-3.1-8b-instruct" for a in items))
        self.assertEqual({"deploying"}, {a["status"] for a in seed()["agents"]})
        old = self.create(instructions="First.", budget=64, delegates=["quality"])
        run = self.submit(step("start", "custom"))
        self.create(instructions="Next.", budget=100)
        next_run = self.submit(request="turn2")
        self.assertEqual(2, next_run["nodes"]["start"]["revision"])
        self.assertEqual(1, run["nodes"]["start"]["revision"])
        self.assertEqual(64, run["nodes"]["start"]["budget"])
        self.assertEqual("First.", old["instructions"])
        self.assertEqual([run], self.command("impact", name="custom", revision=1)["runs"])
        self.assertEqual(run, self.command("inspect", id=run["id"]))
        self.assertEqual(self.state, self.command("state", CLIENT))
        self.assertEqual(dict(left=run, right=next_run), self.command("compare", left=run["id"], right=next_run["id"]))
        self.assertEqual(self.state, json.loads(json.dumps(self.state)))

    def test_governance_and_untrusted_fields(self):
        self.rejected("state", "user:stranger")
        self.rejected("create_agent", CLIENT, name="analyst", kind="profile")
        self.rejected("create_agent", name="X", kind="planner")
        for fields in (dict(kind=[]), dict(kind="shell"), dict(kind="record", instructions="x"),
                       dict(kind="profile", budget=True), dict(kind="planner", budget=513),
                       dict(kind="analyst", model="other"), dict(kind="profile", approval=1),
                       dict(kind="profile", delegates=["*", "profile"]), dict(kind="profile", delegates=[{}]),
                       dict(kind="planner", instructions="\ud800"), dict(kind="planner", instructions="\x00"),
                       dict(kind="planner", instructions="x" * 1001), dict(kind="record", pin={})):
            self.rejected("create_agent", name="custom", **fields)
        created = self.command("create_agent", CLIENT, name="check", kind="quality", instructions="")
        self.command("deploy_agent", CLIENT, name="check", revision=1)
        self.deploy(created)
        for action in ("suspend_agent", "retire_agent"):
            self.rejected(action, CLIENT, name="check", revision=1)
        self.rejected("retire_agent", name="check", revision=True)
        self.command("suspend_agent", name="check", revision=1)
        self.rejected("deploy_agent", CLIENT, name="check", revision=1)
        self.rejected("create_agent", CLIENT, name="check", kind="record")
        self.command("retire_agent", name="check", revision=1)
        self.rejected("deploy_agent", name="check", revision=1)
        self.rejected("workflow", name="invalid", steps=[step("a", "check")])

    def test_bounded_dag_and_all_parents_must_delegate(self):
        self.create(delegates=["report"])
        five = [step("n" + str(i)) for i in range(5)]
        for steps in ([], [step("x"), step("x")], [step("x", "record", "y"), step("y", "record", "x")],
                      [step("x", "profile", "y")], [step("x", revision=2)], [step("x", "profile", {})],
                      [step("x", condition="failure")], [step("x"), step("z", "report", "x", condition="contains")],
                      [step("x", "custom"), step("y"), step("z", "quality", "x", "y")],
                      five + [step("all", "report", *(n["name"] for n in five))],
                      [step("n" + str(i)) for i in range(13)]):
            self.rejected("workflow", name="flow", steps=steps)
        graph = [step("z", "report", "x", "y"), step("x", "custom"), step("y")]
        self.command("workflow", name="flow", steps=graph)
        self.rejected("workflow", name="flow", steps=graph)
        graph[1]["agent"] = "unknown"
        self.assertEqual(["x", "y"], advance(self.state, self.submit(workflow="flow")))
        self.create(delegates=[])
        self.rejected("run", conversation="session", message="sample", request_id="turn2", workflow="flow")

    def test_duplicate_request_and_single_transactional_reservation(self):
        # The store serializes both calls and persists the claim before the worker starts.
        lock = Lock()

        def reserve(index):
            with lock:
                run = self.submit(step("a"))
                ready = advance(self.state, run)
                for name in ready:
                    run["nodes"][name].update(status="dispatching", attempt_id=str(index))
                return run["id"], len(ready)

        with ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(reserve, [1, 2]))
        self.assertEqual(first[0], second[0])
        self.assertEqual(1, first[1] + second[1])
        self.assertEqual(1, len(self.state["runs"]))
        self.rejected("run", conversation="session", request_id="turn1", message="changed")
        self.rejected("run", CLIENT, conversation="session", request_id="turn1", message="sample", steps=[step("a")])
        self.rejected("run", conversation="other", request_id="turn1", message="sample")
        self.command("run", conversation="other", request_id="turn1", message="sample", steps=[step("b")])

    def test_conditions_survive_jsonb_reordering(self):
        run = self.submit(step("z"), step("y", "report", "z", condition="contains", match="yes"),
                          step("a", "profile", "y"), step("b", "report", "z", condition="failure"),
                          step("c", "report", "a", "b", condition="always"))
        finish(run["nodes"]["z"], "YES")
        self.state = json.loads(json.dumps(self.state, sort_keys=True))
        run = self.state["runs"][0]
        self.assertEqual(["c"], advance(self.state, run))
        for name in "ayb":
            self.assertEqual("skipped", run["nodes"][name]["status"])
        finish(run["nodes"]["c"])
        self.assertFalse(advance(self.state, run))
        self.assertEqual("completed", run["status"])
        self.assertFalse(advance(self.state, run))
        self.assertEqual(1, sum(e["action"] == "completed" for e in self.state["events"]))
        retry = self.submit(request="new")
        retry["nodes"]["z"]["status"] = "failed"
        self.assertEqual(["b"], advance(self.state, retry))
        finish(retry["nodes"]["b"])
        self.assertEqual(["c"], advance(self.state, retry))
        finish(retry["nodes"]["c"])
        advance(self.state, retry)
        self.assertEqual("failed", retry["status"])

    def test_human_approval_bound_to_inputs_and_retry(self):
        self.create(approval=True)
        run = self.submit(step("source"), step("decision", "custom", "source"))
        args = dict(id=run["id"], step="decision")
        self.rejected("approve", **args)
        finish(run["nodes"]["source"])
        self.assertFalse(advance(self.state, run))
        self.assertEqual("awaiting_approval", run["status"])
        for action in ("approve", "deny"):
            self.rejected(action, CLIENT, **args)
        self.command("approve", **args)
        self.assertEqual(["decision"], advance(self.state, run))
        self.rejected("approve", **args)
        run["nodes"]["source"]["commit"] = "c" * 32
        self.assertFalse(advance(self.state, run))
        self.command("approve", **args)
        finish(run["nodes"]["decision"])
        advance(self.state, run)
        retry = self.command("retry", **args, request_id="again")
        self.assertEqual("awaiting_approval", retry["status"])
        self.assertNotIn("approved_by", retry["nodes"]["decision"])
        self.command("deny", id=retry["id"], step="decision")
        self.assertEqual("cancelled", retry["status"])
        self.assertFalse(advance(self.state, retry))

    def test_pause_suspend_revoke_resume_cancel_and_retire(self):
        self.create(approval=True)
        run = self.submit(step("a"), step("b", "custom", "a"))
        self.command("pause", CLIENT, id=run["id"])
        self.assertFalse(advance(self.state, run))
        self.command("resume", id=run["id"])
        finish(run["nodes"]["a"])
        advance(self.state, run)
        self.command("approve", step="b", id=run["id"])
        self.command("suspend_agent", name="profile", revision=1)
        self.assertEqual("paused", run["status"])
        self.assertFalse(advance(self.state, run))
        self.rejected("resume", id=run["id"])
        self.command("deploy_agent", name="profile", revision=1)
        self.deploy(agent(self.state, "profile", 1))
        self.command("resume", id=run["id"])
        self.assertEqual("awaiting_approval", run["status"])
        self.command("retire_agent", name="custom", revision=1)
        self.assertEqual("interrupted", run["status"])
        self.assertFalse(advance(self.state, run))
        other = self.submit(step("a"), step("b", "report", "a"), request="new")
        other["nodes"]["a"].update(status="executing", attempt_id="d" * 32)
        self.command("cancel", CLIENT, id=other["id"])
        self.assertEqual("unknown", other["nodes"]["a"]["status"])
        self.assertEqual("cancelled", other["nodes"]["b"]["status"])
        self.assertEqual("d" * 32, other["nodes"]["a"]["attempt_id"])
        self.assertFalse(advance(self.state, other))
        self.rejected("resume", id=other["id"])

    def test_verified_step_retry_preserves_independent_outputs_and_prior_context(self):
        self.command("memory", conversation="session", key="tone", value="plain")
        self.create()
        run = self.submit(step("start"), step("check", "custom", "start"), step("parallel"),
                          step("end", "report", "check", "parallel"))
        self.rejected("retry", id=run["id"], request_id="again")
        for node in run["nodes"].values():
            finish(node)
        advance(self.state, run)
        self.command("memory", conversation="session", key="tone", value="formal")
        self.create()
        args = dict(id=run["id"], step="check", request_id="again")
        retry = self.command("retry", **args)
        self.assertEqual(retry, self.command("retry", **args))
        self.assertEqual("tone: plain", retry["memory"])
        self.assertEqual(run["id"], retry["retry_of"])
        self.assertEqual(1, retry["nodes"]["check"]["revision"])
        self.assertEqual(["check"], advance(self.state, retry))
        self.assertNotIn("commit", retry["nodes"]["end"])
        self.assertEqual(run["id"], retry["nodes"]["parallel"]["reused_from"])
        self.assertEqual(run["nodes"]["start"]["commit"], retry["nodes"]["start"]["commit"])
        self.assertEqual(2, self.submit(request="third")["nodes"]["check"]["revision"])
        self.rejected("retry", id=run["id"], request_id="again")
        self.rejected("retry", id=run["id"], step="other", request_id="another")
        run["nodes"]["start"]["verified"] = False
        self.rejected("retry", id=run["id"], step="end", request_id="another")
        full = self.command("retry", id=run["id"], request_id="full")
        self.assertEqual({"start", "parallel"}, set(advance(self.state, full)))
        agent(self.state, "custom", 1)["pin"]["spec_commit"] = "c" * 32
        self.rejected("retry", id=run["id"], request_id="changed")

    def test_unverified_output_never_reaches_children_or_evaluation(self):
        run = self.submit(step("start"), step("next", "report", "start", condition="always"))
        run["nodes"]["start"].update(status="completed", text="unverified")
        self.assertFalse(advance(self.state, run))
        self.assertEqual("interrupted", run["status"])
        self.rejected("evaluate", run_id=run["id"], step="start", expected="unverified")

    def test_memory_snapshot_and_evaluations(self):
        self.command("memory", conversation="other", key="k", value="other")
        self.command("memory", conversation="session", key="k", value="earlier")
        change = self.command("memory", CLIENT, conversation="session", key="k", value="later")
        self.assertEqual(2, change["revision"])
        run = self.submit(step("start"))
        self.command("memory", conversation="session", key="k", value="x" * 512)
        self.rejected("memory", conversation="session", key="second", value="y" * 512)
        self.assertEqual("k: later", run["memory"])
        finish(run["nodes"]["start"], "count 42")
        for expected, passed in (("42", True), ("COUNT", False)):
            row = self.command("evaluate", CLIENT, run_id=run["id"], step="start", expected=expected)
            self.assertEqual(passed, row["passed"])
        self.assertEqual(row, self.state["evaluations"][0])
        self.assertNotIn("earlier", json.dumps(self.state["events"]))
