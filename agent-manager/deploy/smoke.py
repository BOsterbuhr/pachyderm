"""Check the forwarded Manager via stdio. Only --run submits two synthetic turns."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "2025-06-18"
TOOLS = {"pachyderm_" + name for name in
         "chat_send chat_cancel chat_retry chat_inspect state list_agents create_agent deploy_agent workflow list_workflows run inspect outputs "
         "history retry pause resume cancel compare impact memory list_memory evaluate "
         "preview_run dag list_pipelines list_jobs list_files inspect_pipeline inspect_job inspect_commit "
         "get_file create_repo list_repos create_pipeline create_job".split()}
DAG = dict(record=[], profile=["record"], statistics=["record"], quality=["record"],
           report=["profile", "statistics", "quality"])


class Failed(Exception):
    """Only fixed diagnostic messages may reach the terminal."""


def require(condition, message):
    if not condition:
        raise Failed(message)


def expected_graph(nodes):
    return nodes.keys() == DAG.keys() and all(
        node["agent"] == name and node["needs"] == DAG[name] for name, node in nodes.items())


class Client:
    def __init__(self, process):
        self.process = process
        self.serial = 0

    def rpc(self, method, **params):
        self.serial += 1
        notification = method == "notifications/initialized"
        packet = dict(jsonrpc="2.0", method=method, params=params)
        if not notification:
            packet["id"] = self.serial
        self.process.stdin.write(json.dumps(packet).encode() + b"\n")
        self.process.stdin.flush()
        if notification:
            return
        line = self.process.stdout.readline(256 * 1024)
        require(line.endswith(b"\n"), "Missing or oversized MCP response.")
        response = json.loads(line)
        require(response.get("id") == self.serial and response.get("jsonrpc") == "2.0"
                and "error" not in response, "Unexpected MCP response.")
        return response["result"]

    def call(self, action, **args):
        reply = self.rpc("tools/call", name="pachyderm_" + action, arguments=args)
        require(reply["isError"] is False, "Manager tool failed. Check Console activity.")
        value = reply["structuredContent"]
        require("error" not in value and not value.get("audit_unconfirmed"), "Manager operation or audit unconfirmed.")
        return value

    def ready(self):
        hello = self.rpc("initialize", protocolVersion=PROTOCOL, capabilities={},
                         clientInfo=dict(name="pam-smoke", version="1"))
        require(hello["protocolVersion"] == PROTOCOL and hello["serverInfo"]["name"] == "pachyderm",
                "Unexpected MCP server.")
        self.rpc("notifications/initialized")
        tools = self.rpc("tools/list")["tools"]
        require(len(tools) == len(TOOLS) and {t["name"] for t in tools} == TOOLS,
                "Unexpected Manager tool catalog.")
        state = self.call("state")
        require(state["broker"]["online"] is True, "Worker offline.")
        self.native_reads = state.get("native_reads") is True
        print(f"Manager ready. All {len(TOOLS)} tools discovered and worker online.", flush=True)
        if not self.native_reads:
            print("Live PFS reads unavailable on this Manager.", flush=True)

    def check_files(self, run_id, row):
        files = self.call("list_files", id=run_id, step="statistics")["files"]
        text_hash = sha256(row["text"].encode()).hexdigest()
        manifest = f'{row["output_sha256"]}  agent.json\n{text_hash}  output.txt\n'
        expected = {"agent.json": row["output_sha256"], "output.txt": text_hash,
                    "digest.txt": sha256(manifest.encode()).hexdigest()}
        require(len(files) == len(expected) and all(f["commit"] == row["commit"] for f in files)
                and {f["filename"]: f["sha256"] for f in files} == expected,
                "Statistics file list or checksums do not match the verified output.")
        if self.native_reads:
            live = self.call("get_file", id=run_id, step="statistics", filename="output.txt")
            require(live["filename"] == "output.txt" and live["commit"] == row["commit"]
                    and live["text"] == row["text"] and live["sha256"] == text_hash,
                    "Live output does not match the verified statistics.")
            print("Verified statistics against the live PFS output commit.", flush=True)

    def turn(self, conversation, message, mean, previous=None):
        args = dict(conversation=conversation, request_id=uuid4().hex, message=message)
        if previous is None:
            args["steps"] = [dict(name=k, agent=k, needs=v) for k, v in DAG.items()]
            preview = self.call("preview_run", conversation=conversation, steps=args["steps"])
            require(preview["preview"] is True and expected_graph(preview["nodes"]),
                    "Unexpected workflow preview. No run submitted.")
        # Never replay a mutation, including when the first response was lost.
        run_id = self.call("run", **args)["id"]
        require(re.fullmatch("[a-f0-9]{32}", run_id), "Invalid run ID.")
        print("Submitted run", run_id, flush=True)
        while True:
            run = self.call("inspect", id=run_id, wait_seconds=5)
            require(run["id"] == run_id and run["conversation"] == conversation
                    and run["request_id"] == args["request_id"], "Run identity mismatch.")
            if run["status"] not in ("queued", "running"):
                break
        nodes = run["nodes"]
        require(run["status"] == "completed" and expected_graph(nodes), "Run did not complete all five steps.")
        graph = self.call("dag", conversation=conversation, id=run_id)
        require(graph["id"] == run_id and graph["conversation"] == conversation
                and graph["status"] == "completed" and expected_graph(graph["nodes"]), "Recorded DAG mismatch.")
        for name, node in nodes.items():
            require(node["status"] == "completed"
                    and node["verified"] is True and re.fullmatch("[a-f0-9]{32}", node["commit"])
                    and re.fullmatch("[a-f0-9]{64}", node["output_sha256"])
                    and node["pipeline"] == f"agent-{name}-v{node['revision']}", "Unverified agent or commit.")
            require(all(graph["nodes"][name][k] == node[k]
                        for k in ("pipeline", "commit", "output_sha256", "verified", "status")),
                    "Recorded DAG refers to a different step output.")
            if previous is not None:
                require(node["pipeline"] == previous[name]["pipeline"] and node["commit"] != previous[name]["commit"],
                        "Follow-up did not reuse the pipeline with a fresh commit.")
        output = self.call("outputs", id=run_id, step="statistics")
        row, = output["outputs"]
        stats = json.loads(row["text"])["record"]
        require(output["id"] == run_id and output["status"] == "completed" and row["name"] == "statistics"
                and all(row[k] == nodes["statistics"][k] for k in ("pipeline", "commit", "output_sha256"))
                and stats["count"] == 3 and stats["mean"] == mean, "Statistics or output provenance mismatch.")
        self.check_files(run_id, row)
        print("Verified five steps and mean", mean, flush=True)
        return nodes


def check(runtime, run):
    profile = runtime / "native/platform/manager"
    require(runtime.is_absolute() and not runtime.resolve().is_relative_to(ROOT)
            and all((profile / f).is_file() for f in ("tls.crt", "tls.key", "ca.crt", "port")),
            "Use a complete absolute client profile outside the checkout.")
    port = (profile / "port").read_text(encoding="ascii").strip()
    require(re.fullmatch("[0-9]{4,5}", port) and 1024 <= int(port) <= 65535, "Invalid client tunnel port.")
    with subprocess.Popen([str(ROOT / "pam"), "platform", "--runtime", str(runtime)],
                          env=dict(os.environ, PAM_MANAGER_PORT=port), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            client = Client(proc)
            client.ready()
            if run:
                conversation = "smoke-" + uuid4().hex
                print("Conversation", conversation, flush=True)
                first = client.turn(conversation, "[10,20,30]", 20)
                client.turn(conversation, "[10,20,60]", 30, first)
                print("Verified two turns on the same five pipelines with fresh commits.")
        finally:
            if proc.poll() is None:
                proc.kill()


def timeout(*_):
    raise Failed("Time limit reached. Submitted work may still be running.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path, help="absolute path of generated client directory")
    parser.add_argument("--run", action="store_true", help="create a conversation and run two five-step DAGs")
    parser.add_argument("--timeout", type=int, default=900, help="total time limit in seconds (default 900)")
    args = parser.parse_args(argv)
    previous = signal.signal(signal.SIGALRM, timeout)
    try:
        require(1 <= args.timeout <= 3600, "Use a timeout of 1 to 3600 seconds.")
        signal.alarm(args.timeout)
        check(args.runtime, args.run)
        return 0
    except Failed as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError, RecursionError, KeyboardInterrupt):
        print("Check the client profile, private tunnel and Manager response.", file=sys.stderr)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    if args.run:
        print("Inspect the conversation in Console before resubmitting.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
