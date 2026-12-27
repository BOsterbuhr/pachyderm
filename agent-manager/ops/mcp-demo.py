"""Drive a real local MCP server with two synthetic messages and check PPS/VM receipts."""
import argparse
import itertools
import json
from pathlib import Path
import re
import subprocess
import time


class Client:
    def __init__(self, proc):
        self.proc, self.ids = proc, itertools.count(1)

    def send(self, method, params, *, notify=False):
        frame = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            frame["id"] = next(self.ids)
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()
        if notify:
            return
        raw = self.proc.stdout.readline()
        if not raw:
            raise RuntimeError("MCP server exited.")
        reply = json.loads(raw)
        if reply.get("id") != frame["id"] or "result" not in reply:
            raise RuntimeError("Unexpected MCP response.")
        return reply["result"]

    def call(self, name, **args):
        result = self.send("tools/call", dict(name="pachyderm_" + name, arguments=args))
        value = result["structuredContent"]
        if result["isError"] or value.get("audit_pending"):
            raise RuntimeError(value.get("error", "Audit write pending. Inspect the original run."))
        return value

    def run(self, request, **kwargs):
        accepted = self.call("run", **request, **kwargs)
        print(request["request_id"], accepted["status"], accepted["turn_id"], flush=True)
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            state = self.call("status", **request, wait_seconds=10)
            print(state.get("commit", "preparing"), {k: n["status"] for k, n in state["nodes"].items()}, flush=True)
            if state["status"] == "completed":
                return state
        raise TimeoutError("Check the run in Console.")


def demo(client, conversation):
    client.send("initialize", dict(protocolVersion="2025-06-18", capabilities={},
                                   clientInfo=dict(name="pam-demo", version="1")))
    client.send("notifications/initialized", {}, notify=True)
    print("Tools:", ", ".join(t["name"] for t in client.send("tools/list", {})["tools"]), flush=True)
    request = dict(conversation=conversation, request_id="first")
    roots = ["profile", "statistics", "quality"]
    steps = [dict(name=k, agent=k) for k in roots] + [dict(name="report", agent="report", needs=roots)]
    first = client.run(request, steps=steps, message="[2,4,4,6,null]")
    again = client.call("run", **request, steps=steps, message="[2,4,4,6,null]")
    if not again.get("replayed") or again["commit"] != first["commit"]:
        raise RuntimeError("A duplicate call did not return the original receipt.")
    second = client.run(dict(conversation=conversation, request_id="second"), message="[5,10,15]")
    ids = set()
    for run, expected in ((first, 4), (second, 10)):
        for role, node in run["nodes"].items():
            if (not node["verified"] or not node["sandbox"]["deleted"] or node["commit"] != run["commit"]
                    or node["pipeline"] != first["nodes"][role]["pipeline"]):
                raise RuntimeError("Missing verification or changed native pipeline.")
            ids.add(node["sandbox"]["sandbox_id"])
        stats = client.call("status", conversation=conversation, request_id=run["request_id"], step="statistics")
        if json.loads(stats["nodes"]["statistics"]["text"])["mean"] != expected:
            raise RuntimeError("Incorrect statistics.")
    graph = client.call("dag", conversation=conversation)
    if first["commit"] == second["commit"] or len(ids) != 8 or graph["graph"]["report"]["needs"] != sorted(roots):
        raise RuntimeError("Incorrect lineage or sandbox reuse.")
    print("Verified two commit sets, four persistent pipelines and eight distinct sandbox receipts.")
    print(graph["console"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conversation", default="mcp-demo", type=str)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.conversation):
        parser.error("Invalid demo conversation name.")
    pam = Path(__file__).resolve().parents[1] / "pam"
    with subprocess.Popen([pam, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        demo(Client(proc), args.conversation)
