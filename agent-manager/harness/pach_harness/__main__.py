"""Local CLI. The optional HTTP model is used only on an explicit run or resume."""
import argparse
import json
import os
import sqlite3
import sys
from uuid import uuid4

from .engine import Harness
from .fixture import FixtureModel
from .manager import STAGING, SimulationManager, canonical
from .models import ChatModel
from .operate import arguments, operate
from .store import Store
from .tools import ToolRegistry, demo_tools

TASK = "CHG-1842: review a staging change from three to five replicas."


def build(store, profile):
    if profile == "fixture":
        model = FixtureModel()
        tools = demo_tools()
    else:
        params = json.loads(profile)
        model = ChatModel(params["endpoint"], params["model"],
                          api_key=os.environ.get("PAM_MODEL_API_KEY"))
        tools = ToolRegistry()
    return Harness(store, model, tools, SimulationManager(), profile=profile)


def execute(store, args):
    cmd = args.command
    if cmd == "tree":
        return operate(store, args)
    if cmd in ("start", "demo", "run"):
        fixture = cmd != "run"
        profile = "fixture" if fixture else canonical({"endpoint": args.endpoint, "model": args.model})
        h = build(store, profile)
        task = "Automatic simulation. " + TASK if cmd == "demo" else TASK
        rid = h.start(args.key or uuid4().hex, task if fixture else args.task,
                      staging=fixture, limit=args.limit)
        state = h.advance(rid)
        if cmd == "demo" and state["status"] == "awaiting_review":
            # A simulated target substitution invalidates the first grant.
            h.review(rid, state["pending"]["digest"], allow=True,
                     submitted=dict(STAGING, cluster="prod-01"))
            state = h.advance(rid)
            if state["status"] == "awaiting_review":
                h.review(rid, state["pending"]["digest"], allow=True)
                state = h.advance(rid)
    else:
        rid = args.run_id
        _, state = store.load(rid)
        profile = state["spec"]["profile"]
        if cmd == "resume":
            # Use only operator-supplied endpoint and model on a networked resume.
            if profile != "fixture":
                if not args.endpoint or not args.model:
                    raise ValueError("Supply the same endpoint and model to resume a live model")
                if canonical({"endpoint": args.endpoint, "model": args.model}) != profile:
                    raise ValueError("Model configuration changed")
            h = build(store, profile)
            if args.approve or args.deny:
                h.review(rid, args.approve or args.deny, allow=bool(args.approve))
            elif state["status"] == "suspended":
                h.reopen(rid)
            state = h.advance(rid)
        elif cmd == "suspend":
            state = build(store, "fixture").suspend(rid)
    result = {"run_id": rid, "status": state["status"], "steps": state["steps"],
              "output": state["output"], "review": state["pending"], "external_writes": 0}
    if cmd in ("demo", "inspect", "replay"):
        result["events"] = store.events(rid)
    return result


def main():
    parser = argparse.ArgumentParser(description="Pachyderm harness • local prototype",
                                     epilog="Use ./pamcodex to start Codex with the local MCP server.")
    parser.add_argument("--db", default="harness.sqlite3", help="SQLite session file")
    commands = parser.add_subparsers(dest="command", required=True)
    arguments(commands)
    local = commands.add_parser("local", help="start, check or stop local Agent Manager services")
    local.add_argument("operation", nargs="?", default="start", choices=("start", "status", "stop", "_serve"),
                       metavar="{start,status,stop}")
    platform = commands.add_parser("platform", help="connect an MCP client to the deployed Agent Manager")
    platform.add_argument("--runtime", help="prepared operator runtime (default: .runtime)")
    native = commands.add_parser("pachctl", help="serve native MCP tools using the active pachctl context")
    mode = native.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="expose only read operations")
    mode.add_argument("--allow-delete", action="store_true", help="enable named deletion and squash commands")
    mode.add_argument("--manager", action="store_true", help="also expose workflows on the matching Manager")
    native.add_argument("--runtime", help="Manager client profile directory, requires --manager")
    worker = commands.add_parser("worker", help="run the configured Agent Manager worker")
    worker.add_argument("--runtime", help="prepared operator runtime (default: .runtime)")
    mcp = commands.add_parser("mcp", help="serve native Pachyderm and OpenShell agent tools over MCP stdio")
    mcp.add_argument("--runtime", help="prepared operator runtime (default: .runtime)")
    mcp.add_argument("--workspace", default="default", help="private MCP history name (one server per workspace)")
    chat = commands.add_parser("chat", help="open a live conversation and agent DAG in your browser")
    chat.add_argument("--local-only", action="store_true", help="keep chats off PFS and Console")
    chat.add_argument("--runtime", help="operator runtime directory with the pam-chat publisher")
    chat.add_argument("--port", type=int, default=0, help="browser port for --local-only or a custom provider")
    chat.add_argument("--no-open", action="store_true", help="print the chat URL without opening a browser")
    chat.add_argument("--data-dir", help="private chat history directory (default: .runtime/chat)")
    chat.add_argument("--model", help="default: Mac Llama 3.1 8B. Also qwen-local, gpt-6.3-astra, or an ID for --endpoint")
    chat.add_argument("--endpoint", help="streaming Chat Completions URL, HTTPS or literal loopback HTTP")
    chat.add_argument("--code-tokens", type=int, metavar="N",
                      help="Python generation budget, 128-4096 tokens (default: 4096 Llama, 2048 Qwen, 512 otherwise)")
    for name in ("demo", "start", "run", "inspect", "resume", "replay", "suspend"):
        p = commands.add_parser(name)
        if name in ("start", "demo", "run"):
            p.add_argument("--key", help="reusing a key reopens its existing run")
            p.add_argument("--limit", type=int, default=12)
        else:
            p.add_argument("run_id")
        if name == "run":
            p.add_argument("task")
        if name in ("run", "resume"):
            p.add_argument("--endpoint", required=name == "run")
            p.add_argument("--model", required=name == "run")
        if name == "resume":
            group = p.add_mutually_exclusive_group()
            group.add_argument("--approve", metavar="SIMULATION_DIGEST")
            group.add_argument("--deny", metavar="SIMULATION_DIGEST")
    args = parser.parse_args()
    if args.command == "local":
        from .platform_local import serve
        return serve(args.operation)
    if args.command == "platform":
        from .platform_client import serve
        return serve(args)
    if args.command == "pachctl":
        if args.runtime and not args.manager:
            parser.error("--runtime requires --manager")
        from .pachctl_mcp import serve
        return serve(args)
    if args.command == "worker":
        from .platform_worker import serve
        return serve(args)
    if args.command == "mcp":
        if os.name != "posix":
            parser.error("MCP requires the local Docker Desktop pilot on macOS.")
        from .mcp_server import serve
        return serve(args)
    if args.command == "chat":
        if os.name != "posix":
            parser.error("Browser chat requires macOS or Linux.")
        from .chat import serve
        return serve(args)
    try:
        store = Store(args.db)
        try:
            result = execute(store, args)
        finally:
            store.close()
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
        print(f"Request rejected ({type(exc).__name__}). Check run, digest, configuration and DB.",
              file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 1 if result["status"] in ("failed", "exhausted", "incomplete") else 0


if __name__ == "__main__":
    sys.exit(main())
