"""Manager transaction, scheduler and worker protocol with a synthetic PPS boundary."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from pach_harness import chat_bridge, live_shell, platform_model as model, platform_service as service
from pach_harness.chat_adapter import encode
from pach_harness.chat_pps import PipelineError


STEPS = [dict(name="first", agent="profile"), dict(name="final", agent="report", needs=["first"])]


def digest(packet):
    return sha256(encode(packet)).hexdigest()


def receipt(task, text="synthetic output"):
    policy = sha256(live_shell._encode(live_shell._POLICY)).hexdigest()
    sandbox = dict(attempt_id=task["attempt_id"], driver="vm", deleted=True, sandbox_id="pam-test",
                   image=chat_bridge._IMAGE, policy_sha256=policy, step_sha256="a" * 64,
                   revision=1, version=live_shell.VERSION)
    return dict(text=text, sandbox=sandbox)


class FakeJournal:
    """Only committed JSON survives a simulated restart."""

    def __init__(self):
        state = model.seed()
        for item in state["agents"]:
            name = "agent-" + item["name"] + "-v1"
            item.update(status="deployed", pin=dict(pipeline=name, repo="in-" + name,
                                                    spec_commit=uuid4().hex, version="1"))
        self.save(state)

    def load(self):
        return json.loads(self.data)

    def save(self, state):
        self.data = json.dumps(state, allow_nan=False)


class ManagerServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeJournal()
        self.restart()
        deployment = patch.object(service, "Deployment", autospec=True)
        self.pps = deployment.start().return_value
        self.addCleanup(deployment.stop)
        self.pps.start.side_effect = lambda packet, pin: uuid4().hex
        self.claim(available=False)

    def restart(self):
        self.manager = service.Manager(self.db, None)
        self.addCleanup(self.manager.pool.shutdown)

    def claim(self, available=True, llama=False):
        return self.manager.worker("/claim", dict(available=available, llama=llama))

    def submit(self, request_id="one", steps=STEPS):
        run = self.manager.api(model.CLIENT, "run", dict(conversation="thread", request_id=request_id,
                                                         message="synthetic data", steps=steps))
        self.run_id = run["id"]
        return run

    def inspect(self):
        return self.manager.api(model.CLIENT, "inspect", dict(id=self.run_id))

    def control(self, action, **options):
        return self.manager.api(model.HUMAN, action, dict(id=self.run_id, **options))

    def plan(self):
        return self.manager.change(self.manager.plan)

    def perform(self, operation):
        job, = self.plan()
        self.assertEqual(operation, job[1])
        self.manager.perform(*job)
        return job[2]

    def start(self):
        data = self.perform("start")
        current = self.inspect()["nodes"][data["name"]]
        return dict(attempt_id=data["attempt_id"], commit=current["commit"],
                    pipeline=data["pipeline"], input_sha256=digest(data["_packet"]))

    def claim_ready(self, datum):
        self.assertIsNone(self.manager.datum(datum))
        claim = self.claim()
        self.assertEqual(datum["input_sha256"], digest(claim["task"]))
        token = dict(attempt_id=datum["attempt_id"], lease=claim["lease"])
        return dict(token, result=receipt(claim["task"]))

    def complete(self):
        datum = self.start()
        reply = self.claim_ready(datum)
        self.manager.worker("/complete", reply)
        self.assertEqual(reply["result"], self.manager.datum(datum))
        self.perform("verify")
        return datum

    def test_pinned_commit_before_fanout_retry_and_duplicate_delivery(self):
        original = self.submit()
        self.assertEqual(self.submit(), original)
        primary = self.complete()
        final = self.complete()
        self.assertFalse(self.plan())
        run = self.inspect()
        self.assertEqual("completed", run["status"])
        self.assertEqual(2, self.pps.start.call_count)
        child = self.pps.start.call_args.args[0]
        self.assertEqual({"first": "synthetic output"}, child["inputs"])
        self.assertEqual(primary["commit"], child["dependencies"][0]["commit"])
        self.assertEqual(run["nodes"]["first"]["output_sha256"], child["dependencies"][0]["sha256"])
        self.assertEqual(run["id"], self.submit()["id"])
        self.assertFalse(self.plan())
        retry = self.control("retry", step="final", request_id="again")
        self.run_id = retry["id"]
        self.assertEqual(run["id"], retry["nodes"]["first"]["reused_from"])
        retried = self.complete()
        self.assertNotEqual(final["attempt_id"], retried["attempt_id"])
        self.assertNotEqual(final["commit"], retried["commit"])
        self.assertEqual(3, self.pps.start.call_count)
        self.assertFalse(self.plan())
        self.assertEqual("completed", self.inspect()["status"])
        self.assertEqual(3, len(list(service.attempts(self.db.load()))))

    def test_datum_digest_commit_and_claim_fencing(self):
        self.submit()
        datum = self.start()
        for field in ("input_sha256", "commit", "pipeline", "attempt_id"):
            with self.assertRaises(model.Rejected):
                self.manager.datum(dict(datum, **{field: "wrong"}))
        self.assertFalse(self.claim())
        self.assertIsNone(self.manager.datum(datum))
        start = Barrier(2)

        def claimant(_):
            start.wait(timeout=5)
            return self.claim()

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(claimant, range(2)))
        winner, = [reply for reply in replies if reply]
        reply = dict(attempt_id=datum["attempt_id"], lease=winner["lease"], result=receipt(winner["task"]))
        for path in ("/complete", "/check"):
            with self.assertRaises(model.Rejected):
                self.manager.worker(path, dict(reply, lease="stale"))
        for result in (None, dict(text="unattested"), dict(reply["result"], text=" "),
                       dict(reply["result"], sandbox=dict(reply["result"]["sandbox"], deleted=False)),
                       dict(reply["result"], sandbox=dict(reply["result"]["sandbox"], policy_sha256="0" * 64)),
                       dict(reply["result"], sandbox=dict(reply["result"]["sandbox"], attempt_id="wrong"))):
            with self.assertRaises(model.Rejected):
                self.manager.worker("/complete", dict(reply, result=result))
        self.assertTrue(self.manager.worker("/check", reply)["active"])
        self.assertEqual({}, self.manager.worker("/complete", reply))
        self.assertEqual({}, self.manager.worker("/complete", reply))
        self.assertFalse(self.manager.worker("/check", reply)["active"])
        with self.assertRaises(model.Rejected):
            self.manager.worker("/complete", dict(reply, result=receipt(winner["task"], "different")))
        visible = self.manager.api(model.HUMAN, "state", {})
        self.assertNotIn(winner["lease"], json.dumps(visible))
        self.assertNotIn("synthetic output", json.dumps(visible))
        self.assertNotIn("_result", json.dumps(visible))
        self.assertEqual("verifying", self.inspect()["nodes"]["first"]["status"])
        self.perform("verify")
        with self.assertRaises(model.Rejected):
            self.manager.worker("/complete", reply)

    def test_model_receipts_reject_bad_counts_and_enforce_revision_budget(self):
        self.claim(available=False, llama=True)
        self.submit(steps=[dict(name="planner", agent="planner")])
        self.manager.datum(self.start())
        claim = self.claim(llama=True)
        task = claim["task"]
        auth = dict(attempt_id=task["attempt_id"], lease=claim["lease"])
        result = dict(receipt(task), input_tokens=100, output_tokens=25)
        for invalid in (dict(result, input_tokens=-1), dict(result, input_tokens=True),
                        dict(result, output_tokens="25"), dict(result, output_tokens=task["budget"] + 1)):
            with self.assertRaises(model.Rejected):
                self.manager.worker("/complete", dict(auth, result=invalid))
        self.manager.worker("/complete", dict(auth, result=result))
        self.perform("verify")
        self.assertEqual(125, self.inspect()["nodes"]["planner"]["tokens"])

    def test_interrupted_input_is_never_resubmitted_automatically(self):
        self.submit()
        job, = self.plan()
        self.assertEqual("dispatching", self.db.load()["runs"][0]["nodes"]["first"]["status"])
        self.restart()
        run = self.inspect()
        self.assertEqual("interrupted", run["status"])
        self.assertEqual("unknown", run["nodes"]["first"]["status"])
        self.assertEqual(job[0], run["nodes"]["first"]["attempt_id"])
        self.assertEqual("cancelled", run["nodes"]["final"]["status"])
        self.claim(available=False)
        self.assertFalse(self.plan())
        self.assertEqual(run["id"], self.submit()["id"])
        self.pps.start.assert_not_called()
        retry = self.control("retry", request_id="two")
        self.run_id = retry["id"]
        self.assertNotEqual(job[0], self.start()["attempt_id"])

    def test_restart_preserves_claim_and_verification_without_duplicate_work(self):
        self.submit()
        datum = self.start()
        reply = self.claim_ready(datum)
        self.restart()
        self.assertFalse(self.claim())
        self.assertTrue(self.manager.worker("/check", reply)["active"])
        self.manager.worker("/complete", reply)
        self.restart()
        self.assertFalse(self.claim())
        self.assertEqual(reply["result"], self.manager.datum(datum))
        self.perform("verify")
        self.pps.verify.assert_called_once()
        self.pps.start.assert_called_once()
        self.assertEqual("completed", self.inspect()["nodes"]["first"]["status"])

    def test_pause_suspends_claims_and_descendants_while_existing_worker_drains(self):
        self.submit()
        datum = self.start()
        self.control("pause")
        self.manager.datum(datum)
        self.assertFalse(self.claim())
        self.control("resume")
        reply = self.claim_ready(datum)
        self.control("pause")
        self.manager.worker("/complete", reply)
        self.perform("verify")
        self.assertFalse(self.plan())
        self.assertEqual("paused", self.inspect()["status"])
        self.assertTrue(self.inspect()["nodes"]["first"]["verified"])
        self.control("resume")
        self.assertEqual("final", self.perform("start")["name"])

    def test_cancel_fences_late_worker_and_aborts_only_the_original_commit(self):
        self.submit()
        datum = self.start()
        reply = self.claim_ready(datum)
        self.control("cancel")
        with self.assertRaises(model.Rejected):
            self.manager.worker("/complete", reply)
        with self.assertRaises(model.Rejected):
            self.manager.datum(datum)
        self.perform("abort")
        self.pps.abort.assert_called_once_with(datum["commit"], self.inspect()["nodes"]["first"]["pin"])
        self.assertFalse(self.plan())
        self.assertEqual("cancelled", self.inspect()["status"])
        self.assertNotIn("text", self.inspect()["nodes"]["first"])

    def test_late_verify_cannot_mark_a_cancelled_run_successful(self):
        self.submit()
        datum = self.start()
        self.manager.worker("/complete", self.claim_ready(datum))
        self.pps.verify.side_effect = lambda *args: self.control("cancel")
        self.perform("verify")
        self.assertEqual("cancelled", self.inspect()["status"])
        self.assertEqual("unknown", self.inspect()["nodes"]["first"]["status"])
        self.assertNotIn("text", self.inspect()["nodes"]["first"])
        self.perform("abort")

    def test_failed_readback_and_expired_attempt_require_manual_retry(self):
        self.submit()
        datum = self.start()
        self.manager.worker("/complete", self.claim_ready(datum))
        self.pps.verify.side_effect = PipelineError("Synthetic invalid commit.")
        with patch("builtins.print"):
            self.perform("verify")
        self.assertEqual("interrupted", self.inspect()["status"])
        self.assertNotIn("verified", self.inspect()["nodes"]["first"])
        self.perform("abort")
        self.submit("new")
        reply = self.claim_ready(self.start())
        started = self.inspect()["nodes"]["first"]["started_at"]
        with patch.object(service.time, "time", return_value=started + 2000):
            self.perform("abort")
        self.assertEqual("interrupted", self.inspect()["status"])
        with self.assertRaises(model.Rejected):
            self.manager.worker("/complete", reply)
        self.assertFalse(self.plan())

    def test_recheck_allows_reviewer_to_verify_same_job_and_resume(self):
        self.submit()
        datum = self.start()
        self.manager.worker("/complete", self.claim_ready(datum))
        self.pps.verify.side_effect = PipelineError("Invalid commit.")
        with patch("builtins.print"):
            self.perform("verify")
        self.assertTrue(self.inspect()["recoverable"])
        self.perform("abort")
        with self.assertRaises(model.Rejected):
            self.manager.api(model.CLIENT, "recover", {"id": self.run_id})
        self.assertEqual("paused", self.control("recover")["status"])
        self.pps.verify.side_effect = None
        self.perform("verify")
        self.assertFalse(self.plan())
        self.assertEqual(datum["commit"], self.inspect()["nodes"]["first"]["commit"])
        self.pps.start.assert_called_once()
        self.control("resume")
        self.assertEqual("final", self.perform("start")["name"])

    def test_retry_transient_verification_without_second_input(self):
        self.submit()
        datum = self.start()
        self.manager.worker("/complete", self.claim_ready(datum))
        self.pps.verify.side_effect = [PipelineError("Pachyderm operation unavailable."), None]
        with patch.object(service.time, "sleep"):
            self.perform("verify")
        self.assertEqual("completed", self.inspect()["nodes"]["first"]["status"])
        self.pps.start.assert_called_once()
        self.assertEqual(2, self.pps.verify.call_count)

    def test_refresh_and_expire_disconnected_claim_without_redelivery(self):
        self.submit()
        self.manager.datum(self.start())
        claim = self.manager.worker("/claim", {"available": True, "pending": {}})
        key = claim["task"]["attempt_id"]
        now = service.time.time()
        with patch.object(service.time, "time", return_value=now + 65):
            self.manager.worker("/claim", {"pending": {key: claim["lease"]}})
        with patch.object(service.time, "time", return_value=now + 115):
            self.assertFalse(self.plan())
            self.assertFalse(self.claim())
        with patch.object(service.time, "time", return_value=now + 175):
            self.perform("abort")
        self.assertEqual("interrupted", self.inspect()["status"])
        self.assertFalse(self.claim())
        with self.assertRaises(model.Rejected):
            self.control("recover")

    def test_one_model_lane_and_sanitized_robot_event(self):
        self.claim(available=False, llama=True)
        self.submit(steps=[dict(name=k, agent=k) for k in ("planner", "reviewer", "analyst", "record")])
        jobs = self.plan()
        self.assertEqual({"record", "planner"}, {job[2]["name"] for job in jobs})
        self.assertFalse(self.plan())
        self.manager.audit(dict(tool="pachyderm_run", outcome="success", run_id=self.run_id))
        self.assertEqual(self.run_id, self.db.load()["events"][0]["run_id"])
        with self.assertRaises(model.Rejected):
            self.manager.audit(dict(tool="secret input", outcome="success", run_id=None))

    def test_online_model_and_pipeline_capacity_constraints(self):
        self.submit(steps=[dict(name="model", agent="planner")])
        self.assertFalse(self.plan())
        self.claim(available=False, llama=True)
        self.assertEqual("model", self.perform("start")["name"])
        self.submit("other", [dict(name="again", agent="planner"),
                              *(dict(name=kind, agent=kind) for kind in ("profile", "quality", "report"))])
        jobs = self.plan()
        self.assertEqual(2, len(jobs))
        self.assertEqual(2, len({job[2]["pipeline"] for job in jobs}))
        self.assertNotIn("again", {job[2]["name"] for job in jobs})
        self.assertFalse(self.plan())

    def test_queued_operation_persisted_before_io_and_late_start_stopped(self):
        self.submit()
        entered, finish = Barrier(2), Barrier(2)
        commit = uuid4().hex

        def delayed(packet, pin):
            entered.wait(timeout=5)
            finish.wait(timeout=5)
            return commit

        self.pps.start.side_effect = delayed
        self.manager.tick()
        entered.wait(timeout=5)
        try:
            persisted = self.db.load()["runs"][0]["nodes"]["first"]
            self.assertEqual("dispatching", persisted["status"])
            self.assertEqual(persisted["attempt_id"], self.pps.start.call_args.args[0]["attempt_id"])
            self.manager.tick()
            self.control("cancel")
        finally:
            finish.wait(timeout=5)
            self.manager.pool.shutdown()
        self.pps.start.assert_called_once()
        self.assertEqual("cancelled", self.inspect()["status"])
        self.assertEqual("unknown", self.inspect()["nodes"]["first"]["status"])
        self.assertFalse(self.claim())
        self.perform("abort")
        self.pps.abort.assert_called_once_with(commit, persisted["pin"])

    def test_deployment_revalidation_and_late_retirement(self):
        create = dict(name="check", kind="quality")
        revision = dict(name="check", revision=1)
        self.manager.api(model.CLIENT, "create_agent", create)
        self.manager.api(model.CLIENT, "deploy_agent", revision)
        pin = dict(pipeline="agent-check-v1", repo="in-agent-check-v1", version="1", spec_commit=uuid4().hex)
        self.pps.deploy.return_value = pin
        self.perform("deploy")
        self.assertEqual(pin, model.agent(self.db.load(), "check", 1)["pin"])
        self.manager.api(model.HUMAN, "suspend_agent", revision)
        self.manager.api(model.HUMAN, "deploy_agent", revision)
        self.pps.deploy.return_value = dict(pin, spec_commit=uuid4().hex)
        with patch("builtins.print"):
            self.perform("deploy")
        failed = model.agent(self.db.load(), "check", 1)
        self.assertEqual("failed", failed["status"])
        self.assertEqual(pin, failed["pin"])
        self.manager.api(model.HUMAN, "deploy_agent", revision)
        job, = self.plan()
        self.manager.api(model.HUMAN, "retire_agent", revision)
        self.pps.deploy.return_value = pin
        self.manager.perform(*job)
        self.assertEqual("retired", model.agent(self.db.load(), "check", 1)["status"])

    def test_verified_failure_uses_error_branch_only(self):
        self.submit(steps=[*STEPS, dict(name="fallback", agent="record", needs=["first"], condition="failure")])
        datum = self.start()
        reply = self.claim_ready(datum)
        reply["result"] = dict(error="Synthetic failure.", text="Synthetic failure.")
        self.manager.worker("/complete", reply)
        self.perform("verify")
        self.complete()
        self.assertFalse(self.plan())
        run = self.inspect()
        self.assertEqual("failed", run["status"])
        self.assertTrue(run["nodes"]["first"]["verified"])
        self.assertEqual("skipped", run["nodes"]["final"]["status"])
        self.assertEqual("completed", run["nodes"]["fallback"]["status"])

    def test_cancel_before_submission_avoids_creating_an_input_commit(self):
        self.submit()
        job, = self.plan()
        self.control("cancel")
        self.manager.perform(*job)
        self.pps.start.assert_not_called()
        self.assertFalse(self.plan())
