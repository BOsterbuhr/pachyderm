"""Run a synthetic Node planner against the existing local Python host."""

import argparse
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from pach_harness.host_adapter import HostAdapter, VERSION
from pach_harness.journal import Journal
from pach_harness.models import parse_json
from pach_harness.native_identity import Principal
from pach_harness.store import Store
from pach_harness.tree import AgentTree


_SCRIPT = Path(__file__).resolve().with_name("step.mjs")
_MANAGER = Principal("fixture", "synthetic", "capacity", "manager", "robot:demo")
_TOOLS = {
    "a1": {"spawn_agent", "wait_agent", "inspect_agent", "complete"},
    "a2": {"pfs_put", "pps_run", "pps_inspect", "pfs_get", "complete"},
}
_LIMIT = 9


def _node(step):
    executable = shutil.which("node")
    if not executable:
        raise RuntimeError("Node.js is required for the second runtime")
    payload = json.dumps(step, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > 16384:
        raise ValueError("Oversized step")
    try:
        with TemporaryDirectory() as directory:
            process = subprocess.run([executable, _SCRIPT], input=payload, env={}, cwd=directory,
                                     capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Runtime unavailable") from None
    if process.returncode or process.stderr or not 0 < len(process.stdout) <= 4096:
        raise RuntimeError("Runtime refused or returned an invalid response")
    return process.stdout


@dataclass(frozen=True)
class Turn:
    """Trusted delivery metadata stays in Python. Only request bytes come from Node."""
    run_id: str
    actor: str
    checkpoint: int
    request: bytes


class Review:
    """One local, two-actor fixture with a shared checkpoint and receipt journal."""

    def __init__(self, store, journal, free_m):
        if type(free_m) is not int or free_m not in (400, 500):
            raise ValueError("Unexpected fixture")
        self.free_m = free_m
        self.journal = journal

        def authorize(run_id, actor):
            # Synthetic host binding only. No authentication or external service.
            if run_id != self.tree.run_id or actor not in _TOOLS:
                raise PermissionError
            return _MANAGER

        self.hosts = {
            actor: HostAdapter(store=store, journal=journal, key="node-capacity", manager=_MANAGER,
                               actor=actor, verify=authorize, budget=_LIMIT,
                               goal=f"Simulate a capacity review with {free_m}m CPU free.")
            for actor in _TOOLS
        }
        self.tree = AgentTree(store, self.hosts["a1"].run_id)

    def prepare(self):
        checkpoint, context = self.tree.context()
        # A crash can commit the tree before the receipt. Never skip that gap
        # by generating another step, even when the root already looks complete.
        events = self.journal.events(_MANAGER.tenant, self.tree.run_id)
        expected = [f"node-{i}" for i in range(checkpoint)]
        for status in ("intent", "completed"):
            if [e["call_id"] for e in events if e["status"] == status] != expected:
                raise RuntimeError("Hold for journal reconciliation")
        if context is None:
            return None
        actor = context["agent"]["id"]
        catalog = self.hosts[actor].list_tools()
        allowed = sorted({tool["name"] for tool in catalog["tools"]} & _TOOLS[actor])
        if not allowed or checkpoint != catalog["checkpoint"] or checkpoint >= _LIMIT:
            raise RuntimeError("Unavailable turn")
        response = _node(dict(version=catalog["version"], tools=allowed, free_m=self.free_m,
                              agent=context["agent"]["name"], remaining=context["remaining"],
                              history=[dict(tool=e["tool"], result=e["result"])
                                       for e in context["history"]]))
        return Turn(self.tree.run_id, actor, checkpoint, response)

    def deliver(self, turn):
        if turn.run_id != self.tree.run_id or turn.actor not in self.hosts:
            raise PermissionError("Foreign turn")
        if type(turn.request) is not bytes or not 0 < len(turn.request) <= 4096:
            raise ValueError("Invalid runtime request")
        try:
            request = parse_json(turn.request.decode("utf-8"))
            if not isinstance(request, dict) or request.get("name") not in _TOOLS[turn.actor]:
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Invalid runtime request") from None
        return self.hosts[turn.actor].call_tool(request, version=VERSION, checkpoint=turn.checkpoint,
                                                call_id=f"node-{turn.checkpoint}")

    def run(self):
        while (turn := self.prepare()) is not None:
            self.deliver(turn)
        snapshot = self.tree.snapshot()
        if ([agent["status"] for agent in snapshot["agents"]] != ["completed", "completed"]
                or len(snapshot["jobs"]) != 1 or len(snapshot["events"]) != _LIMIT):
            raise RuntimeError("Incomplete synthetic review")
        return dict(mode="simulation", result=snapshot["agents"][0]["result"],
                    turns=len(snapshot["events"]), job=snapshot["jobs"][0], external_writes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--free-m", type=int, choices=(400, 500), default=400)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with closing(Store(root / "tree.db")) as store, closing(Journal(root / "calls.db")) as journal:
            print(json.dumps(Review(store, journal, args.free_m).run(), indent=2))


if __name__ == "__main__":
    main()
