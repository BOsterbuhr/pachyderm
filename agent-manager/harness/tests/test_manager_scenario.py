"""One offline CHG-1842 review through Manager v1, broker delivery and a separate grant ledger."""

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import broker_step, dispatch_server, envelopes, live_shell
from pach_harness.dispatch_pach import PYTHON_IMAGE, TENANT, RegistrationPach
from pach_harness.dispatch_store import DispatchStore
from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.host_adapter import HostAdapter, VERSION
from pach_harness.journal import Journal
from pach_harness.live_pach import PachError, _encode
from pach_harness.stage_gateway import SimulatedRoute, simulate_scale
from pach_harness.store import Store

if __package__:
    from .test_envelopes import Client, OWNER, STEP
    from .test_live_pach import Cluster, PROJECT
    from .test_live_shell import Gateway
else:
    from test_envelopes import Client, OWNER, STEP
    from test_live_pach import Cluster, PROJECT
    from test_live_shell import Gateway


class ManagerScenario(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(Store(":memory:")))
        self.journal = self.enterContext(closing(Journal(":memory:")))
        self.owner = replace(OWNER, tenant=TENANT, project=PROJECT)
        self.now = 1000
        self.requester, self.approver, self.writer, self.auditor = roles = [
            Principal("shop", "fixture", role) for role in ("requester", "approver", "writer", "auditor")]
        self.book = SimulatedGrants(self.root / "grant.db", "shop", "fixture",
                                    {p: p.subject for p in roles}, clock=lambda: self.now)
        self.send = Mock()
        self.route = SimulatedRoute(self.send, "stage-01", client_retries=0,
                                    mesh_retries=0, follow_redirects=False)
        self.client = Client(self.transport)
        self.delivery = 0
        self.lost = None

    def adapter(self, actor):
        def verify(run, current):
            self.assertEqual((run, current), (self.host.run_id, actor))
            return self.owner

        return HostAdapter(store=self.store, journal=self.journal, manager=self.owner, actor=actor,
                           verify=verify, key=self.key, **self.spec)

    def transport(self, path, raw):
        # Only step has an in-process binding. Supply local run and proposal fixtures.
        self.delivery += 1
        delivery = f"{self.delivery:032x}"
        request = envelopes.decode_request(path, raw)
        if path == STEP:
            reply = envelopes.host_step(self.host, raw, delivery_id=delivery)
            if request["call_id"] == "spawn-capacity" and self.lost is None:
                self.lost = raw, json.loads(reply)
                raise TimeoutError("lost the committed spawn reply")
            return 200, reply

        data = request["data"]
        if request["operation"] == "run":
            self.key, self.spec = request["call_id"], data
            self.host = self.adapter("a1")
            result = dict(run_id=self.host.run_id, checkpoint=self.store.load(self.host.run_id)[0])
        else:
            self.assertEqual(request["operation"], "action")
            self.assertEqual(data["run_id"], self.host.run_id)
            digest = self.book.propose(self.requester, data["run_id"], request["call_id"],
                                       Scale(**data["proposal"]))
            row = self.book.inspect(self.auditor, digest)
            result = dict(run_id=row["run"], digest=digest, state=row["state"], target_effect="unknown")
        return 200, _encode(dict(request, delivery_id=delivery, data=result))

    def step(self, actor, tool, **args):
        self.host = self.adapter(actor)
        checkpoint = self.host.list_tools()["checkpoint"]
        call = dict(name=tool, arguments=dict(args=args, reason="Review CHG-1842 capacity."))
        data = dict(version=VERSION, checkpoint=checkpoint, run_id=self.host.run_id, call=call)
        reply = self.client.step(call_id=f"step-{checkpoint}", data=data)
        return reply["data"]["outcome"]["result"]

    def capacity(self):
        ledger = self.enterContext(closing(DispatchStore(self.root / "dispatch.db")))

        def manager(operation, body):
            self.assertIn(operation, ("bind", "inspect", "release", "claim"))
            args = dispatch_server._arguments(_encode(body), operation, (TENANT, PROJECT))
            return getattr(ledger, operation)(*args)

        cluster = Cluster()
        pach = RegistrationPach(project=PROJECT, manager=manager, pachctl="pachctl")
        pach._cmd = cluster
        pach.provision()
        saved = Mock()
        commit = pach.submit(broker_step.TASK, saved)
        binding, packet = saved.call_args.args
        self.assertEqual(cluster.files["tasks@" + commit], ("/task.json", _encode(packet)))
        receipt = ledger.register(binding)
        self.assertEqual(ledger.register(binding), receipt)
        cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(receipt))
        cluster.job_changes["details"] = {
            "input": {"pfs": dict(project=PROJECT, repo="tasks", repo_type="user", name="tasks",
                                  branch="master", glob="/task.json", commit=commit)},
            "transform": pach._job_transform(),
        }
        proof = pach.verify_and_release()
        shell = live_shell.LiveOpenShell(cli=sys.executable, home=self.root,
                                         gateway="pam-pilot", image=PYTHON_IMAGE)
        gateway = Gateway()

        def call(*args, **kwargs):
            if args[:2] == ("sandbox", "exec"):
                self.assertEqual(ledger.inspect(binding)["state"], "claimed")
                # Execute only the trusted, fixed capacity program after a successful claim.
                gateway.exec_result = subprocess.run(
                    [sys.executable, "-I", "-B", "-S", "-c", broker_step._STEP], input=broker_step.TASK,
                    capture_output=True, check=True, timeout=5, env={}).stdout
            return gateway(*args, **kwargs)

        shell._call = call
        with patch.object(live_shell.time, "sleep"):
            execution = broker_step.execute(manager, shell, binding, proof)
            with self.assertRaisesRegex(PachError, "already claimed"):
                broker_step.execute(manager, shell, binding, proof)
        self.assertEqual(gateway.request, dict(source=broker_step._STEP, payload=json.loads(broker_step.TASK)))
        for operation in ("sandbox create", "sandbox exec", "sandbox delete"):
            self.assertEqual(gateway.operations().count(operation), 1)
        self.assertIsNone(gateway.item)
        ledger.complete(binding, receipt["reservation_id"], proof["delivery_id"], execution)
        record = ledger.inspect(binding)
        self.assertEqual(record, dict(state="completed", reservations=1, deliveries=1, claims=1,
                                      receipt=receipt, execution=execution))
        return record["execution"]["result"]

    def test_chg_1842(self):
        spec = dict(goal="Review CHG-1842 before scaling cart from three to five replicas.", budget=8)
        first = self.client.run(call_id="review-1842", data=spec)
        duplicate = self.client.run(call_id="review-1842", data=spec)
        run = first["data"]["run_id"]
        self.assertNotEqual(first["delivery_id"], duplicate["delivery_id"])
        self.assertEqual(duplicate["data"], dict(run_id=run, checkpoint=0))

        call = dict(name="spawn_agent", arguments=dict(reason="Check available CPU.",
                    args=dict(name="Capacity", task="Review CHG-1842 capacity.")))
        data = dict(version=VERSION, checkpoint=0, run_id=run, call=call)
        with self.assertRaises(TimeoutError):
            self.client.step(call_id="spawn-capacity", data=data)
        raw, lost = self.lost
        self.host = self.adapter("a1")
        retry = self.client.step(call_id="spawn-capacity", data=json.loads(raw)["data"])
        self.assertNotEqual(lost["delivery_id"], retry["delivery_id"])
        self.assertEqual(lost["data"], retry["data"])
        child = retry["data"]["outcome"]["result"]["id"]
        self.assertEqual(child, "a2")
        self.assertEqual([e["status"] for e in self.journal.events(TENANT, run)],
                         ["intent", "completed", "cached"])
        self.assertEqual(self.store.load(run)[0], 1)

        capacity = self.capacity()
        self.assertEqual(capacity, dict(decision="HOLD", shortfall_m=100))
        report = f"{capacity['decision']} CHG-1842 with a {capacity['shortfall_m']}m CPU shortfall."
        commit = self.step(child, "pfs_put", path="report.md", content=report)["commit"]
        self.step("a1", "wait_agent", id=child)
        self.step(child, "complete", result=report)
        inspected = self.step("a1", "inspect_agent", id=child)
        self.assertEqual((inspected["status"], inspected["result"]), ("completed", report))
        self.assertEqual(self.step("a1", "pfs_get", commit=commit)["content"], inspected["result"])
        self.step("a1", "complete", result=inspected["result"])
        version, state = self.store.load(run)
        self.assertEqual(version, 7)
        self.assertEqual([(a["id"], a["status"], a["result"]) for a in state["agents"]],
                         [(actor, "completed", report) for actor in ("a1", child)])

        # Separate synthetic authority exercise. A completed review grants no staging rights.
        proposal = dict(run_id=run, proposal=asdict(Scale()))
        action = self.client.action(call_id="scale-1842", data=proposal)["data"]
        self.assertEqual(self.client.action(call_id="scale-1842", data=proposal)["data"], action)
        digest = action["digest"]
        self.assertEqual(action, dict(run_id=run, digest=digest, state="pending", target_effect="unknown"))
        with self.assertRaises(PermissionError):
            self.book.approve(self.requester, digest)
        with self.assertRaises(PermissionError):
            simulate_scale(self.book, self.writer, digest, Scale(), route=self.route)
        self.book.approve(self.approver, digest)
        self.assertEqual(self.book.inspect(self.auditor, digest)["expires"], self.now + 300)
        with self.assertRaises(PermissionError):
            simulate_scale(self.book, self.approver, digest, Scale(), route=self.route)
        self.now += 300
        with self.assertRaises(PermissionError):
            simulate_scale(self.book, self.writer, digest, Scale(), route=self.route)
        row = self.book.inspect(self.auditor, digest)
        self.assertEqual((row["state"], row["attempt"], row["reply"]), ("revoked", None, None))
        self.send.assert_not_called()
