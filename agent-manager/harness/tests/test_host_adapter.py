import json
import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from pach_harness.host_adapter import HostAdapter, VERSION
from pach_harness.journal import Journal
from pach_harness.native_identity import Principal
from pach_harness.review_feed import ReviewFeed
from pach_harness.store import Store
from pach_harness.tree import AgentTree, TOOLS


MANAGER = Principal("coordinator", "acme", "review", "manager", "robot:coordinator")


def request(tool, **args):
    return dict(name=tool, arguments=dict(args=args, reason="Review the synthetic case."))


class HostAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "tree.sqlite"
        self.calls = self.root / "calls.sqlite"
        self.host = self.open_host()
        self.tree = AgentTree(self.host.store, self.host.run_id)

    def open_host(self, actor="a1", owner=MANAGER, **overrides):
        store, journal = Store(self.db), Journal(self.calls)
        self.addCleanup(store.close)
        self.addCleanup(journal.close)
        settings = dict(store=store, journal=journal, goal="Synthetic review", key="review-1",
                        manager=owner, actor=actor, verify=Mock(return_value=owner))
        return HostAdapter(**{**settings, **overrides})

    def events(self):
        return self.host.journal.events(MANAGER.tenant, self.host.run_id)

    def send(self, host, tool, **args):
        document = host.list_tools()
        self.assertIn(tool, [item["name"] for item in document["tools"]])
        step = document["checkpoint"]
        call_id = f"call-{step}"
        response = host.call_tool(request(tool, **args), version=document["version"],
                                  checkpoint=step, call_id=call_id)
        self.assertEqual(response["version"], VERSION)
        self.assertEqual(response["checkpoint"], step + 1)
        self.assertEqual(response["call_id"], call_id)
        return response["result"]

    def test_scoped_discovery_and_all_ten_tools_share_observer_history(self):
        host, child = self.host, self.open_host("a2")
        doc = host.list_tools()
        self.assertEqual(doc["version"], "pach_harness.tree.v1")
        self.assertIn("Hidden delegation is unobserved", doc["coverage"])
        self.assertEqual([tool["name"] for tool in doc["tools"]], list(TOOLS))
        put = next(tool for tool in doc["tools"] if tool["name"] == "pfs_put")
        path = put["inputSchema"]["properties"]["args"]["properties"]["path"]
        self.assertEqual(path["not"], {"pattern": "^/"})
        doc["tools"].clear()
        self.assertEqual(len(host.list_tools()["tools"]), 10)
        self.assertEqual(self.send(host, "spawn_agent", name="Reader", task="Read"), {"id": "a2"})
        self.send(child, "pfs_put", path="notes/report.md", content="Two words")
        self.assertNotIn("complete", [tool["name"] for tool in host.list_tools()["tools"]])
        self.send(host, "wait_agent", id="a2")
        job = self.send(child, "pps_run", commit="c1", pipeline="review-notes")
        self.send(child, "complete", result="Reviewed")
        self.assertEqual(self.send(host, "inspect_agent", id="a2")["result"], "Reviewed")
        self.assertEqual(self.send(host, "pps_inspect", job=job["job"])["input_commit"], "c1")
        report = self.send(host, "pfs_get", commit=job["output_commit"])
        self.assertIn("Words: 2", report["content"])
        self.assertEqual(len(self.send(host, "list_agents")["agents"]), 1)
        self.send(host, "cancel_agent", id="a2")
        self.assertEqual(self.send(host, "complete", result="Done"), {"status": "completed"})
        self.assertEqual({event["tool"] for event in self.events()}, set(TOOLS))

        observer = Principal("viewer", "acme", "review", "observer", "robot:viewer")
        policy = self.root / "policy.json"
        policy.write_text(json.dumps(dict(schema=1, principals=[asdict(observer)], revoked=[])))
        feed = ReviewFeed(self.db, policy, Mock(return_value=observer))
        view = feed.read(host.run_id, object())
        self.assertEqual(view["version"], 11)
        self.assertEqual(view["jobs"][0]["agent_id"], "a2")
        self.assertNotIn("Two words", json.dumps(view))

    def test_lost_spawn_reply_across_hosts_and_conflicts(self):
        call = request("spawn_agent", name="Reader", task="Read")
        envelope = dict(version=VERSION, checkpoint=0, call_id="stable-id")
        # A separate host process commits the call and exits without a reply.
        sender = """
import json
import sys
from contextlib import closing
from pach_harness.host_adapter import HostAdapter
from pach_harness.journal import Journal
from pach_harness.native_identity import Principal
from pach_harness.store import Store

owner = Principal("coordinator", "acme", "review", "manager", "robot:coordinator")
call, envelope = json.load(sys.stdin)
with closing(Store(sys.argv[1])) as store, closing(Journal(sys.argv[2])) as journal:
    host = HostAdapter(store=store, journal=journal, manager=owner, actor="a1",
                       key="review-1", goal="Synthetic review", verify=lambda run, actor: owner)
    host.call_tool(call, **envelope)
"""
        subprocess.run([sys.executable, "-B", "-S", "-W", "error", "-c", sender, self.db, self.calls],
                       input=json.dumps([call, envelope]), text=True, check=True, timeout=10,
                       cwd=Path(__file__).resolve().parents[1])
        peer = self.open_host()
        self.assertEqual(peer.run_id, self.host.run_id)
        replay = peer.call_tool(call, **envelope)
        self.assertEqual(replay["result"], {"id": "a2"})
        self.assertEqual(len(self.tree.snapshot()["agents"]), 2)
        self.assertEqual([event["status"] for event in self.events()], ["intent", "completed", "cached"])
        self.assertEqual(len({event["delivery_id"] for event in self.events()}), 2)
        for changed in (request("spawn_agent", name="Reader", task="Write"), request("list_agents"),
                        dict(call, arguments=dict(call["arguments"], reason="New purpose"))):
            with self.assertRaisesRegex(ValueError, "already bound"):
                peer.call_tool(changed, **envelope)
        with self.assertRaisesRegex(ValueError, "already bound"):
            self.open_host("a2").call_tool(call, **envelope)
        self.send(self.open_host("a2"), "complete", result="Read")
        with self.assertRaisesRegex(ValueError, "already bound"):
            peer.call_tool(call, **dict(envelope, checkpoint=2))
        with self.assertRaisesRegex(ValueError, "stale"):
            peer.call_tool(call, **dict(envelope, call_id="fresh-id"))
        self.assertEqual(len(self.tree.snapshot()["events"]), 2)
        self.assertNotIn("fresh-id", {event["call_id"] for event in self.events()})

    def test_authorization_is_run_specific_and_attempts_spend_shared_budget(self):
        other = self.open_host(key="review-2", budget=1)
        self.assertNotEqual(other.run_id, self.host.run_id)

        def verify(run_id, actor):
            if (run_id, actor) != (self.host.run_id, "a1"):
                raise PermissionError
            return MANAGER

        other.verify.side_effect = verify
        with self.assertRaises(PermissionError):
            other.list_tools()
        with self.assertRaises(PermissionError):
            other.call_tool(request("list_agents"), version=VERSION, checkpoint=0, call_id="list")
        other.verify.side_effect = None
        self.send(other, "list_agents")
        self.assertEqual(other.list_tools()["tools"], [])
        self.assertEqual(self.host.list_tools()["checkpoint"], 0)
        self.assertEqual(self.events(), [])

    def test_terminal_receipt_is_available_after_restart(self):
        envelope = dict(version=VERSION, checkpoint=0, call_id="done")
        call = request("complete", result="Done")
        receipt = self.host.call_tool(call, **envelope)
        self.host.journal.close()
        self.host.store.close()
        restarted = self.open_host()
        self.assertEqual(restarted.call_tool(call, **envelope), receipt)
        self.assertEqual(len(restarted.store.events(restarted.run_id)), 1)
        with self.assertRaises(PermissionError):
            restarted.list_tools()

    def test_revocation_and_scope_checks_precede_cached_responses(self):
        host = self.host
        call = request("list_agents")
        envelope = dict(version=VERSION, checkpoint=0, call_id="list")
        host.call_tool(call, **envelope)
        host.verify.assert_called_once_with(host.run_id, "a1")
        for field in ("tenant", "project", "subject", "principal", "role"):
            wrong = replace(MANAGER, **{field: "other"})
            with self.subTest(field=field):
                with self.assertRaises((ValueError, PermissionError)):
                    self.open_host(owner=wrong)
                host.verify.return_value = wrong
                with self.assertRaises(PermissionError):
                    host.call_tool(call, **envelope)
                with self.assertRaises(PermissionError):
                    host.list_tools()
        host.verify.side_effect = RuntimeError("private authentication detail")
        with self.assertRaisesRegex(PermissionError, "^host_denied$"):
            host.call_tool(call, **envelope)
        for field in ("manager", "actor", "run_id"):
            with self.assertRaises(FrozenInstanceError):
                setattr(host, field, "other")
        child = self.open_host("a2")
        with self.assertRaises(PermissionError):
            child.list_tools()
        with self.assertRaises(PermissionError):
            child.call_tool(call, **dict(envelope, checkpoint=1, call_id="foreign"))
        self.assertEqual(len(self.events()), 2)

    def test_unknown_commit_after_checkpoint_never_reexecutes(self):
        call = request("pfs_put", path="report.md", content="review")
        envelope = dict(version=VERSION, checkpoint=0, call_id="write")
        with patch.object(self.host.journal, "_finish", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.host.call_tool(call, **envelope)
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            self.open_host().call_tool(call, **envelope)
        self.assertEqual(len(self.tree.snapshot()["artifacts"]), 1)
        self.assertEqual([event["status"] for event in self.events()], ["intent", "blocked"])

    def test_bad_requests_never_consume_a_turn(self):
        call = request("list_agents")
        envelope = dict(version=VERSION, checkpoint=0, call_id="call")
        malformed = [None, {}, dict(call, arguments=[]), request("shell"), request("complete", result=""),
                     request("pfs_put", path="notes", content="token=synthetic"),
                     request("pps_run", pipeline="other", commit="c1"),
                     request("pfs_put", path="notes", content="x" * 8193)]
        for name in ("tenant", "project", "actor", "run_id", "token", "endpoint", "call_id"):
            malformed.extend([dict(call, **{name: "bad"}), request("list_agents", **{name: "bad"}),
                              dict(call, arguments=dict(call["arguments"], **{name: "bad"}))])
        for path in ("/report.md", "../a", "folder/../b", "C:\\report", "https://example.invalid"):
            malformed.append(request("pfs_put", path=path, content="public"))
        for bad in malformed:
            with self.assertRaises(ValueError):
                self.host.call_tool(bad, **envelope)
        for bad in (dict(version="v2"), dict(checkpoint=True), dict(checkpoint=-1), dict(checkpoint=1),
                    dict(call_id=""), dict(call_id="../call"), dict(call_id="a" * 129)):
            with self.assertRaises(ValueError):
                self.host.call_tool(call, **dict(envelope, **bad))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.tree.context()[0], 0)

    def test_sibling_denial_is_durable_and_does_not_leak_content(self):
        self.send(self.host, "spawn_agent", name="Writer", task="Write")
        writer = self.open_host("a2")
        self.send(writer, "pfs_put", path="report", content="private sibling content")
        self.send(self.host, "spawn_agent", name="Sibling", task="Review")
        self.send(writer, "list_agents")
        envelope = dict(version=VERSION, checkpoint=4, call_id="sibling")
        before = self.tree.store.remaining(self.tree.run_id)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "^tool_rejected$"):
                self.open_host("a3").call_tool(request("pfs_get", commit="c1"), **envelope)
        self.assertEqual(self.tree.store.remaining(self.tree.run_id), before - 1)
        self.assertEqual(len(self.tree.snapshot()["events"]), 4)
        self.assertNotIn("private sibling content", json.dumps(self.events()))
