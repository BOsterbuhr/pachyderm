"""Only the trusted fixture launcher can choose actor, identity and persistence."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import mcp_adapter as mcp
from pach_harness.host_adapter import HostAdapter, VERSION
from pach_harness.journal import Journal
from pach_harness.native_identity import Principal
from pach_harness.store import Store
from pach_harness.tree import AgentTree


OWNER = Principal("coordinator", "acme", "review", "manager", "robot:coordinator")


def rpc(key, method, **params):
    message = dict(jsonrpc="2.0", method=method, params=params)
    if key is not None:
        message["id"] = key
    return message


HELLO = rpc(0, "initialize", protocolVersion=mcp.PROTOCOL, capabilities={},
            clientInfo=dict(name="fixture", version="1"))
READY = rpc(None, "notifications/initialized")


def call(key=1, tool="spawn_agent", checkpoint=0, call_id="spawn-1", **args):
    return rpc(key, "tools/call", name=tool,
               arguments=dict(args=args, reason="Synthetic review"),
               _meta={mcp.TURN: dict(version=VERSION, checkpoint=checkpoint, call_id=call_id)})


def spawn(key=1):
    return call(key, name="Capacity", task="Review quota")


def lines(*messages):
    return b"".join(json.dumps(m).encode() + b"\n" for m in messages)


class MCPTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "tree.db"
        self.calls = Path(temp.name) / "calls.db"
        self.store, self.journal = Store(self.db), Journal(self.calls)
        self.addCleanup(self.store.close)
        self.addCleanup(self.journal.close)
        self.verify = Mock(return_value=OWNER)
        self.host = HostAdapter(store=self.store, journal=self.journal, manager=OWNER, actor="a1",
                                key="review", goal="Synthetic review", verify=self.verify)

    def exchange(self, data):
        output = BytesIO()
        mcp.serve(self.host, BytesIO(data), output)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def send(self, *messages):
        return self.exchange(lines(HELLO, READY, *messages))[1:]

    def history(self):
        return self.journal.events(OWNER.tenant, self.host.run_id)

    def test_handshake_scoped_catalog_and_notification_silence(self):
        responses = self.exchange(lines(rpc(2, "tools/list"), HELLO, rpc(3, "tools/list"),
                                        READY, spawn(None), rpc(4, "tools/list"),
                                        rpc(5, "resources/list"), rpc(6, "ping")))
        self.assertEqual([r["id"] for r in responses], [2, 0, 3, 4, 5, 6])
        for i in (0, 2):
            self.assertEqual(responses[i]["error"]["code"], -32002)
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(responses[1]["result"]["capabilities"], {"tools": {}})
        catalog = responses[3]["result"]
        self.assertEqual(len(catalog["tools"]), 10)
        self.assertEqual(catalog["_meta"][mcp.TURN]["checkpoint"], 0)
        self.assertIn("Hidden delegation is unobserved", catalog["_meta"][mcp.TURN]["coverage"])
        self.assertEqual(responses[4]["error"]["code"], -32601)
        self.assertEqual(responses[5]["result"], {})
        self.assertEqual(self.history(), [])
        self.verify.assert_called_once_with(self.host.run_id, "a1")

    def test_real_stdio_lost_reply_new_host_and_revocation(self):
        # The first process loses its output after committing. A new process
        # can supply fresh RPC IDs without changing the original host envelope.
        entry = """
import sys
from contextlib import closing
from pach_harness.mcp_adapter import serve
from pach_harness.host_adapter import HostAdapter
from pach_harness.journal import Journal
from pach_harness.native_identity import Principal
from pach_harness.store import Store
owner = Principal('coordinator', 'acme', 'review', 'manager', 'robot:coordinator')
with closing(Store(sys.argv[1])) as store, closing(Journal(sys.argv[2])) as journal:
    serve(HostAdapter(store=store, journal=journal, manager=owner, actor='a1',
                      key='review', goal='Synthetic review', verify=lambda run, actor: owner))
"""
        subprocess.run([sys.executable, "-B", "-S", "-W", "error", "-c", entry, self.db, self.calls],
                       input=lines(HELLO, READY, spawn()), stdout=subprocess.DEVNULL,
                       cwd=Path(__file__).resolve().parents[1], timeout=10, check=True)
        replay, denied = self.send(spawn("retry"), rpc(2, "tools/list"))
        result = replay["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertEqual(result["structuredContent"]["result"], {"id": "a2"})
        self.assertEqual(denied["error"]["code"], -32001)  # The child owns the next turn.
        self.assertEqual([e["status"] for e in self.history()], ["intent", "completed", "cached"])
        for principal in (None, replace(OWNER, tenant="peer")):
            self.verify.return_value = principal
            for blocked in self.send(spawn(), rpc(2, "tools/list")):
                self.assertEqual(blocked["error"]["code"], -32001)
        self.assertEqual(len(self.history()), 3)
        self.assertEqual(len(AgentTree(self.store, self.host.run_id).snapshot()["agents"]), 2)

    def test_envelope_cannot_select_scope_or_rebind_call(self):
        for field in ("actor", "manager", "project", "tenant", "token"):
            packet = spawn()
            packet["params"]["_meta"][mcp.TURN][field] = "private"
            result, = self.send(packet)
            self.assertEqual(result["error"]["code"], -32602)
            self.assertNotIn("private", json.dumps(result))
        for field, value in (("version", "other"), ("checkpoint", False), ("call_id", "../x")):
            packet = spawn()
            packet["params"]["_meta"][mcp.TURN][field] = value
            self.assertEqual(self.send(packet)[0]["error"]["code"], -32602)
        self.assertEqual(self.history(), [])
        changed = spawn(3)
        changed["params"]["arguments"]["args"]["task"] = "Different"
        stale = spawn(4)
        stale["params"]["_meta"][mcp.TURN]["call_id"] = "new"
        accepted, duplicate, conflict, rejected = self.send(spawn(), spawn(), changed, stale)
        self.assertIn("result", accepted)
        self.assertEqual(duplicate["error"]["code"], -32600)
        for response in (conflict, rejected):
            self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(len(self.history()), 2)

    def test_rejected_tool_result_is_stable(self):
        packet = call(tool="inspect_agent", id="a99")
        packet2 = dict(packet, id=2)
        for reply in self.send(packet, packet2):
            self.assertTrue(reply["result"]["isError"])
            self.assertEqual(reply["result"]["content"], [dict(type="text", text="Tool rejected")])
        self.assertEqual([e["status"] for e in self.history()], ["intent", "completed", "cached"])

    def test_unknown_effect_is_held_without_reexecution_or_error_text(self):
        with patch.object(AgentTree, "apply", side_effect=RuntimeError("private")) as apply:
            for response in self.send(spawn(), spawn(2)):
                self.assertEqual(response["error"]["code"], -32603)
                self.assertNotIn("private", json.dumps(response))
            apply.assert_called_once()
        self.assertEqual([e["status"] for e in self.history()], ["intent", "unknown", "blocked"])

    def test_malformed_oversized_and_unterminated_frames_never_execute(self):
        start = lines(HELLO, READY)
        for malformed in (b'{"id":0,"id":1}', b'{"id":NaN}', b'\xff', b'[' * 2000):
            self.assertEqual(self.exchange(start + malformed + b"\n")[-1]["error"]["code"], -32700)
        for suffix in (b" " * mcp.MAX_LINE + lines(spawn()), lines(spawn()).rstrip()):
            self.assertEqual(len(self.exchange(start + suffix)), 1)
        with patch.object(mcp, "MAX_MESSAGES", 2):
            self.assertEqual(len(self.exchange(start + lines(spawn()))), 1)
        self.assertEqual(self.history(), [])
        with self.assertRaises(TypeError):
            mcp.serve(None, BytesIO(), BytesIO())
