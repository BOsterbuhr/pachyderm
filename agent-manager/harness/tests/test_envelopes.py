"""Exercise the retained v1 wire examples and real local host with no network."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from pach_harness import envelopes, grants
from pach_harness.host_adapter import HostAdapter, VERSION
from pach_harness.journal import Journal
from pach_harness.native_identity import Principal
from pach_harness.store import Store
from pach_harness.tree import TOOLS

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from api.client import Client
sys.path.pop(0)

FIXTURE = json.loads((ROOT / "api/fixtures/v1.json").read_bytes())
OPS = FIXTURE["operations"]
STEP = "/manager/v1/step"
OWNER = Principal("coordinator", "acme", "review", "manager", "robot:coordinator")


def wire(row):
    return json.dumps(row).encode()


class Messages(unittest.TestCase):
    def test_generated_outputs_current_and_pinned_v1_roundtrips(self):
        subprocess.run([sys.executable, "-B", "-S", "-W", "error", "api/generate.py", "--check"],
                       cwd=ROOT, check=True, timeout=10)
        self.assertEqual(set(OPS), {"run", "step", "action", "artifact", "export"})
        for name, case in OPS.items():
            with self.subTest(name=name):
                transport = Mock(return_value=(200, wire(case["response"])))
                request = case["request"]
                result = getattr(Client(transport), name)(call_id=request["call_id"], data=request["data"])
                self.assertEqual(result, case["response"])
                transport.assert_called_once()
                path, body = transport.call_args.args
                self.assertEqual(path, "/manager/v1/" + name)
                self.assertEqual(json.loads(body), request)

    def test_errors_are_typed_and_status_specific(self):
        request = OPS["step"]["request"]
        for status, error in FIXTURE["errors"].items():
            with self.subTest(status=status):
                transport = Mock(return_value=(int(status), wire(error)))
                with self.assertRaises(envelopes.ManagerError) as caught:
                    Client(transport).step(call_id=request["call_id"], data=request["data"])
                self.assertEqual(caught.exception.status, int(status))
                self.assertEqual(caught.exception.code, error["code"])
                self.assertEqual(caught.exception.delivery_id, error["delivery_id"])
                transport.assert_called_once()
                for bad in (dict(error, code="unknown"), dict(error, message="private"),
                            dict(error, operation="action"), dict(error, call_id="different")):
                    with self.assertRaises(envelopes.ProtocolError):
                        envelopes.decode_response(STEP, wire(request), int(status), wire(bad))
        for status in (301, 401, 403, 500, "409", True, None):
            with self.assertRaises(envelopes.ProtocolError):
                envelopes.decode_response(STEP, wire(request), status, wire(FIXTURE["errors"]["409"]))

    def test_invalid_inputs_fail_before_transport(self):
        transport = Mock()
        client = Client(transport)
        step = OPS["step"]["request"]["data"]
        for data in (dict(step, version="v2"), dict(step, actor="a2"), dict(step, tenant="other"),
                     dict(step, checkpoint=True), dict(step, checkpoint=-1), dict(step, call={"name": "shell"}),
                     dict(step, call=dict(step["call"], arguments=dict(args={}, reason="Read")))):
            with self.assertRaises(envelopes.ProtocolError):
                client.step(call_id="valid", data=data)
        for change in (dict(cluster="prod"), dict(deployment="other"), dict(replicas=5.0),
                       dict(replicas=True), dict(approved=True), dict(token="hidden"), dict(uid="U2")):
            data = deepcopy(OPS["action"]["request"]["data"])
            data["proposal"].update(change)
            with self.assertRaises(envelopes.ProtocolError):
                client.action(call_id="valid", data=data)
        for key in ("", "wrong\n", "a" * 129):
            with self.assertRaises(envelopes.ProtocolError):
                client.run(call_id=key, data=OPS["run"]["request"]["data"])
        transport.assert_not_called()

    def test_strict_wire_and_event_compatibility(self):
        request = OPS["step"]["request"]
        duplicate = b'{"version":"wrong",' + wire(request)[1:]
        for raw in (wire(dict(request, version="v2")), wire(dict(request, operation="run")),
                    wire(dict(request, delivery_id="1" * 32)), duplicate, b'{"x":NaN}',
                    b'\xff', b' ' * (1 << 20) + wire(request), b'[' * 2000):
            with self.assertRaises(envelopes.ProtocolError):
                envelopes.decode_request(STEP, raw)
        for row in ("legacy_event", "event"):
            self.assertEqual(envelopes.read_event("demo-run", wire(FIXTURE[row])), FIXTURE["event"])
        with self.assertRaises(envelopes.ProtocolError):
            envelopes.read_event("other", wire(FIXTURE["event"]))
        with self.assertRaises(envelopes.ProtocolError):
            envelopes.read_event("demo-run", wire(dict(FIXTURE["event"], version="v2")))

    def test_bundled_historical_events_remain_readable(self):
        for name in ("signed/snapshot.json", "native-tree.json"):
            tree = json.loads((ROOT / "evidence" / name).read_bytes())
            self.assertTrue(tree["events"])
            for event in tree["events"]:
                self.assertEqual(envelopes.read_event(tree["run_id"], wire(event))["event"], event)

    def test_mismatched_success_and_transport_failures_do_not_retry(self):
        expected = OPS["step"]["response"]
        request = OPS["step"]["request"]
        for change in (dict(call_id="other"), dict(delivery_id="missing"), dict(version="v2"),
                       dict(data=dict(expected["data"], run_id="other")),
                       dict(data=dict(expected["data"], checkpoint=2)),
                       dict(data=dict(expected["data"], outcome=dict(name="pfs_put", result=dict(commit="c1"))))):
            with self.assertRaises(envelopes.ProtocolError):
                envelopes.decode_response(STEP, wire(request), 200, wire(dict(expected, **change)))
        for name, change in (("artifact", dict(artifact=dict(OPS["artifact"]["response"]["data"]["artifact"],
                                                             id="c2"))),
                             ("export", dict(gaps=["Missing event"])), ("export", dict(target_effect="applied")),
                             ("action", dict(state="approved"))):
            response = deepcopy(OPS[name]["response"])
            response["data"].update(change)
            with self.assertRaises(envelopes.ProtocolError):
                envelopes.decode_response("/manager/v1/" + name, wire(OPS[name]["request"]), 200, wire(response))
        transport = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            Client(transport).step(call_id=request["call_id"], data=request["data"])
        transport.assert_called_once()

    def test_synthetic_proposal_uses_the_same_digest_as_grants(self):
        requester = grants.Principal("synthetic", "local", "requester")
        with tempfile.TemporaryDirectory() as root:
            ledger = grants.SimulatedGrants(Path(root) / "grant.db", "synthetic", "local",
                                            {requester: "requester"})
            case = OPS["action"]
            request = envelopes.decode_request("/manager/v1/action", wire(case["request"]))
            data = request["data"]
            self.assertEqual(asdict(grants.Scale()), data["proposal"])
            for _ in range(2):
                digest = ledger.propose(requester, data["run_id"], request["call_id"],
                                        grants.Scale(**data["proposal"]))
                self.assertEqual(digest, case["response"]["data"]["digest"])


class LocalHost(unittest.TestCase):
    def setUp(self):
        self.store = self.enterContext(closing(Store(":memory:")))
        self.journal = self.enterContext(closing(Journal(":memory:")))
        self.verify = Mock(return_value=OWNER)
        self.host = self.adapter("a1")
        self.delivery = 0

    def adapter(self, actor):
        return HostAdapter(store=self.store, journal=self.journal, manager=OWNER, actor=actor,
                           verify=self.verify, key="run-id", **OPS["run"]["request"]["data"])

    def send(self, path, raw):
        self.assertEqual(path, STEP)
        self.delivery += 1
        return 200, envelopes.host_step(self.host, raw, delivery_id=f"{self.delivery:032x}")

    def test_old_host_receipt_and_new_client_share_one_spawn(self):
        legacy = FIXTURE["host_v1"]
        old_reply = self.host.call_tool(legacy["request"], **legacy["headers"])
        self.assertEqual(old_reply, legacy["response"])
        step = OPS["step"]["request"]
        data = dict(step["data"], run_id=self.host.run_id)
        recovered = Client(self.send).step(call_id=step["call_id"], data=data)
        self.assertEqual(recovered["data"]["outcome"]["result"], old_reply["result"])
        events = self.journal.events(OWNER.tenant, self.host.run_id)
        self.assertEqual([e["status"] for e in events], ["intent", "completed", "cached"])
        self.assertEqual(len({e["delivery_id"] for e in events}), 2)
        self.assertEqual(len(self.store.load(self.host.run_id)[1]["agents"]), 2)
        self.verify.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            Client(self.send).step(call_id=step["call_id"], data=data)
        self.verify.side_effect = None
        with self.assertRaises(PermissionError):
            Client(self.send).step(call_id=step["call_id"], data=dict(data, run_id="foreign"))
        self.assertEqual(events, self.journal.events(OWNER.tenant, self.host.run_id))

    def test_all_ten_tool_shapes_roundtrip(self):
        seen = set()

        def submit(actor, name, /, **args):
            self.host = self.adapter(actor)
            checkpoint = self.host.list_tools()["checkpoint"]
            call = dict(name=name, arguments=dict(args=args, reason="Review synthetic case."))
            data = dict(run_id=self.host.run_id, version=VERSION, checkpoint=checkpoint, call=call)
            reply = Client(self.send).step(call_id=f"step-{checkpoint}", data=data)
            seen.add(reply["data"]["outcome"]["name"])
            return reply["data"]["outcome"]["result"]

        submit("a1", "spawn_agent", name="Reader", task="Review")
        submit("a2", "pfs_put", path="report.md", content="HOLD")
        submit("a1", "wait_agent", id="a2")
        job = submit("a2", "pps_run", pipeline="review-notes", commit="c1")
        submit("a2", "complete", result="HOLD")
        submit("a1", "inspect_agent", id="a2")
        submit("a1", "pps_inspect", job=job["job"])
        artifact = submit("a1", "pfs_get", commit="c1")
        artifact.pop("content")
        self.assertEqual(artifact, OPS["artifact"]["response"]["data"]["artifact"])
        submit("a1", "list_agents")
        submit("a1", "cancel_agent", id="a2")
        submit("a1", "complete", result="HOLD")
        self.assertEqual(seen, set(TOOLS))
        for event in self.store.events(self.host.run_id):
            self.assertEqual(envelopes.read_event(self.host.run_id, wire(event))["event"], event)
