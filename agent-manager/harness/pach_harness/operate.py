"""Drive a model-operated session and export a read-only Console snapshot."""
from pathlib import Path
import json
import os
from uuid import uuid4

from .tree import AgentTree
from .tree_fixture import GOAL, TreeFixture
from .tree_provider import TreeModel


def arguments(commands):
    p = commands.add_parser("tree", help="let a model operate a simulated PFS, PPS and agent tree")
    p.add_argument("--goal", help="a task for a configured model provider")
    p.add_argument("--endpoint")
    p.add_argument("--model")
    p.add_argument("--key", help="stable submission key, also used for restart")
    p.add_argument("--console", type=Path, help="new HTML snapshot path")
    p.add_argument("--snapshot", type=Path, help="new JSON snapshot path")
    p.add_argument("--inspect", metavar="RUN_ID", help="read a stored tree offline")


def export(path, content):
    if path:
        with path.open("x", encoding="utf-8") as f:
            f.write(content)


def operate(store, args):
    from .console import render
    supplied = (args.endpoint, args.model, args.goal)
    if args.inspect:
        if any(supplied) or args.key:
            raise ValueError("Inspect only accepts a run ID and output paths")
        tree = AgentTree(store, args.inspect)
        snapshot = tree.snapshot()
    elif any(supplied):
        if not all(supplied):
            raise ValueError("Supply goal, endpoint and model together")
        model = TreeModel(args.endpoint, args.model, api_key=os.environ.get("PAM_MODEL_API_KEY"))
        tree = AgentTree.create(store, args.goal, args.key or uuid4().hex,
                                {"provider": args.endpoint, "model": args.model})
        snapshot = tree.run(model)
    else:
        tree = AgentTree.create(store, GOAL, args.key or uuid4().hex)
        snapshot = tree.run(TreeFixture())
    export(args.console, render(snapshot))
    export(args.snapshot, json.dumps(snapshot, indent=2, ensure_ascii=True))
    root = snapshot["agents"][0]
    return {"run_id": tree.run_id, "status": root["status"], "result": root["result"],
            "failed_agents": sum(a["status"] == "failed" for a in snapshot["agents"]),
            "mode": "simulated PFS, PPS and agent management", "agents": len(snapshot["agents"]),
            "events": len(snapshot["events"]), "artifacts": len(snapshot["artifacts"]),
            "jobs": len(snapshot["jobs"]), "external_writes": 0}
