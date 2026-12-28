"""Manager resource admission and replay checks without native services."""
from copy import deepcopy
import unittest

from pach_harness import platform_model as model


PIPELINE = dict(name="summarize", input_repo="daily-input", kind="analyst", approval=True,
                instructions="Summarize totals.", description="Daily totals", budget=192, delegates=["report"])
JOB = dict(pipeline="summarize", conversation="daily", request_id="first", message="[3,5]")


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.state = model.seed()

    def call(self, action, args, actor=model.CLIENT):
        return model.apply(self.state, actor, action, args)

    def reject(self, action, args, actor=model.CLIENT):
        before = deepcopy(self.state)
        with self.assertRaises(model.Rejected):
            self.call(action, args, actor)
        self.assertEqual(before, self.state)

    def replay(self, action, args, expected):
        before = deepcopy(self.state)
        self.assertEqual(self.call(action, dict(reversed(list(args.items())))), expected)
        self.assertEqual(before, self.state)

    def ready(self, name="daily-input", actor=model.CLIENT):
        repo = self.call("create_repo", dict(name=name), actor)
        repo["status"] = "ready"
        return repo

    def deployed(self):
        self.ready()
        item = self.call("create_pipeline", PIPELINE)
        item.update(status="deployed", pin=dict(pipeline="summarize", repo="daily-input",
                                                version="1", spec_commit="a" * 32))
        return item

    def test_repository_replay_reconciles_one_uncertain_identity(self):
        args = dict(name="daily-input")
        repo = self.call("create_repo", args)
        self.assertEqual((repo["owner"], repo["status"]), (model.CLIENT, "creating"))
        identity = repo["_identity"]
        self.replay("create_repo", args, repo)
        self.reject("create_pipeline", PIPELINE)
        repo["status"] = "unconfirmed"
        self.reject("create_repo", args, model.HUMAN)
        check = self.call("create_repo", args)
        self.assertEqual((check["status"], check["_identity"]), ("checking", identity))
        self.replay("create_repo", args, check)
        self.reject("create_pipeline", PIPELINE)
        check["status"] = "ready"
        self.replay("create_repo", args, check)
        self.assertEqual(len(self.state["repos"]), 1)
        self.assertEqual([e["action"] for e in self.state["events"]], ["check_repo", "create_repo"])

    def test_pipeline_requires_exclusive_ready_owned_repo_and_exact_definition(self):
        self.reject("create_pipeline", PIPELINE)
        self.ready("other", model.HUMAN)
        self.reject("create_pipeline", dict(PIPELINE, input_repo="other"))
        repo = self.ready()
        self.reject("create_pipeline", PIPELINE, model.HUMAN)
        self.reject("create_pipeline", dict(PIPELINE, name=repo["name"]))
        self.reject("create_pipeline", dict(PIPELINE, name="record"))
        pipeline = self.call("create_pipeline", PIPELINE)
        self.assertEqual((pipeline["owner"], pipeline["revision"], pipeline["status"]),
                         (model.CLIENT, 1, "deploying"))
        self.assertEqual(pipeline["_repo_id"], repo["_identity"])
        self.assertEqual(repo["pipeline"], pipeline["name"])
        for key, value in PIPELINE.items():
            self.assertEqual(pipeline[key], value)
        self.replay("create_pipeline", PIPELINE, pipeline)
        self.replay("create_repo", dict(name="daily-input"), repo)
        self.reject("create_pipeline", PIPELINE, model.HUMAN)
        self.reject("create_job", JOB)
        self.reject("create_repo", dict(name="summarize"))
        self.reject("create_pipeline", dict(PIPELINE, name="different"))
        self.ready("another-input")
        for change in (dict(input_repo="another-input"), dict(kind="planner"), dict(approval=False),
                       dict(instructions="Changed"), dict(delegates=["*"]), dict(budget=191)):
            with self.subTest(change=change):
                self.reject("create_pipeline", dict(PIPELINE, **change))
        pipeline["status"] = "failed"
        self.replay("create_pipeline", PIPELINE, pipeline)

    def test_reserved_names_invalid_policies_and_untrusted_fields(self):
        self.ready()
        for invalid in ("agent-x-v1", "in-agent-x-v1", "trailing-", "../other", "a" * 25, "-flag", True):
            with self.subTest(invalid=invalid):
                self.reject("create_repo", dict(name=invalid))
                self.reject("create_pipeline", dict(PIPELINE, name=invalid))
                self.reject("create_pipeline", dict(PIPELINE, input_repo=invalid))
        for change in (dict(kind="shell"), dict(approval=1), dict(kind="record"), dict(budget=513),
                       dict(delegates=["report", "report"]), dict(transform={"cmd": ["no"]})):
            self.reject("create_pipeline", dict(PIPELINE, **change))
        for action, args in (("create_repo", dict(name="new")), ("create_pipeline", PIPELINE),
                             ("create_job", JOB)):
            self.reject(action, args, "robot:other")
            for extra in (dict(owner=model.HUMAN), dict(project="other"), dict(image="arbitrary"),
                          dict(actor=model.HUMAN), dict(_identity="forged")):
                self.reject(action, dict(args, **extra))

    def test_job_pins_selected_pipeline_despite_newer_agent_and_requires_human_approval(self):
        original = self.deployed()
        fresh = self.call("create_agent", dict(name="summarize", kind="quality"))
        fresh.update(status="deployed", pin=dict(pipeline="agent-summarize-v2", version="1",
                                                 repo="in-agent-summarize-v2", spec_commit="b" * 32))
        self.replay("create_pipeline", PIPELINE, original)
        run = self.call("create_job", JOB)
        self.assertEqual((run["status"], run["owner"]), ("awaiting_approval", model.CLIENT))
        self.assertEqual(set(run["nodes"]), {"job"})
        node = run["nodes"]["job"]
        self.assertEqual((node["revision"], node["pin"]), (1, original["pin"]))
        self.assertEqual(node["status"], "awaiting_approval")
        self.assertEqual(node["instructions"], PIPELINE["instructions"])
        self.replay("create_job", JOB, run)
        control = dict(id=run["id"], step="job")
        self.reject("approve", control)
        self.reject("deny", control)
        self.call("approve", control, model.HUMAN)
        self.assertEqual(model.advance(self.state, run), ["job"])
        self.replay("create_job", JOB, run)
        self.reject("create_job", dict(JOB, message="different"))
        self.reject("create_job", dict(JOB, pipeline="agent-summarize-v2"))
        self.reject("create_job", JOB, model.HUMAN)
        self.reject("run", {k: v for k, v in JOB.items() if k != "pipeline"})
        self.assertEqual(len(self.state["runs"]), 1)
        second = self.call("create_job", dict(JOB, conversation="next"))
        self.assertNotEqual(second["id"], run["id"])

    def test_job_rejects_unknown_ambiguous_or_suspended_pipeline_and_custom_overrides(self):
        agent = self.deployed()
        for change in (dict(pipeline="unknown"), dict(message=" "), dict(message="a" * 4001),
                       dict(approval=False), dict(revision=2), dict(steps=[]), dict(workflow="other"),
                       dict(command="not-an-agent"), dict(commit="0" * 32)):
            self.reject("create_job", dict(JOB, **change))
        self.state["agents"].append(deepcopy(agent))
        self.reject("create_job", JOB)
        self.state["agents"].pop()
        self.call("suspend_agent", dict(name="summarize", revision=1), model.HUMAN)
        self.reject("create_job", JOB)

    def test_pipeline_can_join_existing_agent_graph_and_reuse_the_same_pins(self):
        agent = self.deployed()
        for name in ("record", "report", "quality"):
            model.agent(self.state, name, 1).update(status="deployed", pin=dict(pipeline=f"agent-{name}-v1"))
        steps = [dict(name="src", agent="record"), dict(name="analysis", agent="summarize", needs=["src"]),
                 dict(name="end", agent="report", needs=["analysis"])]
        self.call("workflow", dict(name="daily", steps=steps))
        args = dict(conversation="summary", message="[2,4]", request_id="one")
        first = self.call("run", dict(args, workflow="daily"))
        second = self.call("run", dict(args, request_id="two"))
        for run in (first, second):
            self.assertEqual(run["nodes"]["analysis"]["pin"], agent["pin"])
            self.assertEqual(run["nodes"]["end"]["needs"], ["analysis"])
        steps[-1]["agent"] = "quality"
        self.reject("run", dict(args, steps=steps, request_id="forbidden"))
