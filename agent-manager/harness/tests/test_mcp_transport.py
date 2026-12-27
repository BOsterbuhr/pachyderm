"""Standard MCP clients never need actor credentials or private turn envelopes."""
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, call, patch

from pach_harness import mcp_adapter as mcp
from test_mcp_adapter import HELLO, READY, lines, rpc


class PipelineTransportTests(unittest.TestCase):
    def setUp(self):
        self.host = Mock(spec=["list_tools", "call_tool"])
        self.tools = [dict(name="run", inputSchema=dict(type="object"))]
        self.host.list_tools.return_value = self.tools
        self.host.call_tool.return_value = {"message": "done\nπ"}

    def exchange(self, data):
        sink = BytesIO()
        mcp.serve_tools(self.host, BytesIO(data), sink)
        return [json.loads(line) for line in sink.getvalue().splitlines()]

    def test_standard_client_negotiation_discovery_and_calls(self):
        meta = {"progressToken": 1, mcp.TURN: {"actor": "private"}}
        init = dict(HELLO, params=dict(HELLO["params"], protocolVersion="future", _meta=meta))
        self.host.call_tool.side_effect = [{"message": "done\nπ"}, {"error": "Unknown tool"}]
        replies = self.exchange(lines(
            rpc(-1, "tools/list"), init, rpc(1, "tools/call", name="run"),
            rpc(None, "notifications/initialized", _meta=meta), rpc(None, "tools/call", name="run"),
            rpc(2, "ping", _meta=meta), rpc(3, "tools/list", _meta=meta),
            rpc("job", "tools/call", name="run", arguments={"x": 5}, _meta=meta),
            rpc(4, "tools/call", name="unknown")))
        self.assertEqual([r["id"] for r in replies], [-1, 0, 1, 2, 3, "job", 4])
        for index in (0, 2):
            self.assertEqual(replies[index]["error"]["code"], -32002)
        hello = replies[1]["result"]
        self.assertEqual(hello["protocolVersion"], mcp.PROTOCOL)
        self.assertEqual(hello["serverInfo"]["name"], "pachyderm")
        self.assertEqual(hello["capabilities"], {"tools": {}})
        self.assertEqual(replies[3]["result"], {})
        self.assertEqual(replies[4]["result"], {"tools": self.tools})
        self.assertEqual(self.host.mock_calls, [call.list_tools(), call.call_tool("run", {"x": 5}),
                                              call.call_tool("unknown", {})])
        self.assertNotIn("private", json.dumps(replies))
        for reply, receipt in zip(replies[5:], [{"message": "done\nπ"}, {"error": "Unknown tool"}]):
            result = reply["result"]
            self.assertEqual(result["isError"], "error" in receipt)
            self.assertEqual(result["structuredContent"], receipt)
            self.assertEqual(json.loads(result["content"][0]["text"]), receipt)

    def test_invalid_request_shapes_and_frames_never_reach_host(self):
        bad = [{"name": "run", "actor": "peer"}, {"name": ""}, {"name": "run", "_meta": 0},
               {"name": 7}, {"name": "run", "arguments": []}, {"arguments": {}}]
        data = lines(HELLO, READY, *(rpc(i, "tools/call", **params) for i, params in enumerate(bad, 1)))
        data += b'{"id":8,"id":9}\n' + b" " * mcp.MAX_LINE + lines(rpc(10, "tools/call", name="run"))
        replies = self.exchange(data)[1:]
        self.assertEqual([r["error"]["code"] for r in replies], [-32602] * len(bad) + [-32700])
        self.assertEqual(self.host.mock_calls, [])
        with self.assertRaises(TypeError):
            mcp.serve_tools(Mock(spec=mcp.HostAdapter), BytesIO(), BytesIO())

    def test_long_lived_session_rejects_duplicate_and_hides_internal_errors(self):
        self.host.call_tool.side_effect = [RuntimeError("private"), PermissionError("private"), {"ok": True}]
        with patch.object(mcp, "MAX_MESSAGES", 3):
            replies = self.exchange(lines(HELLO, READY, *(rpc(i, "tools/call", name="run")
                                                          for i in [1, 1, 2, 3])))[1:]
        self.assertEqual([r["error"]["code"] for r in replies[:-1]], [-32603, -32600, -32001])
        self.assertNotIn("private", json.dumps(replies))
        self.assertEqual(replies[-1]["result"]["structuredContent"], {"ok": True})
        self.assertEqual(self.host.call_tool.call_count, 3)
