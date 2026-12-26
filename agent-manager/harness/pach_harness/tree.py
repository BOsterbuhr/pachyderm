"""Model-facing operations on a shared, bounded tree in a local simulation."""
from copy import deepcopy
import hashlib
import re

from .store import Store, TurnBudgetExhausted

TOOLS = {
    "spawn_agent": {"name": "Reviewer", "task": "Review the change"},
    "list_agents": {},
    "inspect_agent": {"id": "a2"},
    "wait_agent": {"id": "a2"},
    "cancel_agent": {"id": "a2"},
    "pfs_put": {"path": "/report.md", "content": "Source text"},
    "pfs_get": {"commit": "c1"},
    "pps_run": {"pipeline": "review-notes", "commit": "c1"},
    "pps_inspect": {"job": "j1"},
    "complete": {"result": "Short summary of findings"},
}
TERMINAL = {"completed", "cancelled", "failed", "incomplete"}
MAX_AGENTS, MAX_DEPTH, MAX_STEPS = 10, 3, 20
MAX_TURNS = MAX_AGENTS * MAX_STEPS


def bounded(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Invalid or oversized field")
    value.encode("utf-8")
    return value


def _node(ident, name, task, parent=None):
    return {"id": ident, "name": name, "task": task, "status": "queued", "result": "",
            "parent_id": parent["id"] if parent else None, "depth": parent["depth"] + 1 if parent else 0}


def _find(items, ident):
    for item in items:
        if item["id"] == ident:
            return item
    raise ValueError("Unknown or unavailable object")


def _descendants(state, ident):
    ids = {ident}
    for other in state["agents"]:
        if other["parent_id"] in ids:
            ids.add(other["id"])
    return ids - {ident}


def _visible(state, agent):
    return _descendants(state, agent["id"]) | {agent["id"]}


def _cancel_pending(state, branch):
    scope = _visible(state, branch)
    for agent in state["agents"]:
        if agent["id"] in scope and agent["status"] not in TERMINAL:
            agent["status"] = "cancelled"
            state["waiting"].pop(agent["id"], None)


def _read(items, ident, scope):
    item = _find(items, ident)
    if item["agent_id"] not in scope:
        raise ValueError("Unknown or unavailable object")
    return item


def _put(state, owner, path, content):
    if not re.fullmatch(r"/?[A-Za-z0-9][A-Za-z0-9._-]{0,79}(/[A-Za-z0-9][A-Za-z0-9._-]{0,79})*", path):
        raise ValueError("Invalid artifact path")
    artifact = {"id": f'c{len(state["artifacts"])+1}', "agent_id": owner,
                "path": "/" + path.lstrip("/"), "content": content,
                "digest": hashlib.sha256(content.encode()).hexdigest()}
    state["artifacts"].append(artifact)
    return artifact["id"]


class AgentTree:
    """The host binds the caller to the next actor. Tool arguments never select the caller."""
    def __init__(self, store: Store, run_id: str):
        self.store, self.run_id = store, run_id

    @staticmethod
    def initial(goal):
        root = _node("a1", "Coordinator", bounded(goal, 4096))
        return {"goal": goal, "mode": "simulation", "agents": [root],
                "artifacts": [], "jobs": [], "history": {"a1": []},
                "waiting": {}, "cursor": 0}

    @classmethod
    def create(cls, store, goal, key, profile="fixture", *, budget=MAX_TURNS):
        if type(budget) is not int or not 1 <= budget <= MAX_TURNS:
            raise ValueError(f"Shared turn budget must be between 1 and {MAX_TURNS}")
        initial = cls.initial(goal)
        run_id = store.create(key, {"tree_v1": goal, "profile": profile}, initial,
                              turn_limit=budget)
        return cls(store, run_id)

    def snapshot(self):
        version, state = self.store.load(self.run_id)
        public = {k: state[k] for k in ("goal", "mode", "agents", "artifacts", "jobs")}
        return dict(public, run_id=self.run_id, events=self.store.events(self.run_id)[:version])

    @staticmethod
    def _next(state):
        agents = state["agents"]
        for i in range(len(agents)):
            agent = agents[(state["cursor"] + i) % len(agents)]
            if agent["status"] in TERMINAL:
                continue
            waiting = state["waiting"].get(agent["id"])
            if waiting and _find(agents, waiting)["status"] not in TERMINAL:
                continue
            return agent
        return None

    def context(self):
        version, state = self.store.load(self.run_id)
        return version, self.turn_context(state, self.store.remaining(self.run_id))

    @classmethod
    def turn_context(cls, state, remaining):
        agent = cls._next(state)
        if agent is None:
            return None
        ident = agent["id"]
        tools = deepcopy(TOOLS)
        if agent["depth"] >= MAX_DEPTH or len(state["agents"]) >= MAX_AGENTS:
            tools.pop("spawn_agent")
        children = [a for a in state["agents"] if a["parent_id"] == ident]
        if any(a["status"] not in TERMINAL for a in children):
            tools.pop("complete")
        waited = state["waiting"].get(ident)
        remaining = min(MAX_STEPS - len(state["history"][ident]), remaining)
        return {"agent": agent, "children": children, "tools": tools,
                "wait_result": _find(state["agents"], waited) if waited else None,
                "history": state["history"][ident][-16:], "remaining": remaining}

    def _operation(self, s, actor, tool, args):
        return self._simulate(s, actor, tool, args)

    @staticmethod
    def _simulate(s, actor, tool, args):
        aid = actor["id"]
        visible = _visible(s, actor)
        if tool == "spawn_agent":
            name = bounded(args["name"], 48)
            if not name.isprintable() or any(a["name"] == name for a in s["agents"]):
                raise ValueError("Agent name must be unique and printable")
            if len(s["agents"]) >= MAX_AGENTS or actor["depth"] >= MAX_DEPTH:
                raise ValueError("Agent budget exhausted")
            child = _node(f'a{len(s["agents"])+1}', name, bounded(args["task"], 2048), actor)
            s["agents"].append(child)
            s["history"][child["id"]] = []
            return {"id": child["id"]}, "spawn", f'Delegated to {name}'
        if tool == "list_agents":
            agents = [a for a in s["agents"] if a["id"] in visible - {aid}]
            return {"agents": agents}, "decision", f'Listed {len(agents)} descendants'
        if tool in ("inspect_agent", "wait_agent", "cancel_agent"):
            target = args["id"]
            if target not in visible - {aid}:
                raise ValueError("Outside the caller subtree")
            child = _find(s["agents"], target)
            if tool == "inspect_agent":
                return child, "decision", f'Inspected {child["name"]}'
            if tool == "wait_agent":
                if child["status"] not in TERMINAL:
                    s["waiting"][aid] = target
                return child, "decision", f'Checked dependency on {child["name"]}'
            _cancel_pending(s, child)
            return child, "cancel", f'Closed pending work under {child["name"]}'
        if tool == "pfs_put":
            c = _put(s, aid, bounded(args["path"], 200), bounded(args["content"], 8192))
            return {"commit": c}, "pfs", f'Published {args["path"]} at {c}'
        if tool == "pfs_get":
            item = _read(s["artifacts"], args["commit"], visible)
            return item, "pfs", f'Read {item["path"]} at {item["id"]}'
        if tool == "pps_run":
            item = _read(s["artifacts"], args["commit"], {aid})
            if args["pipeline"] != "review-notes":
                raise ValueError("Only the approved review pipeline may run")
            jid = f'j{len(s["jobs"])+1}'
            document = item["content"]
            report = (f'Input: {item["id"]}\nLines: {len(document.splitlines())}\n'
                      f'Words: {len(document.split())}\nSHA-256: {item["digest"]}\n')
            output = _put(s, aid, f"/reviews/{jid}.txt", report)
            job = {"id": jid, "agent_id": aid, "pipeline": "review-notes",
                   "input_commit": item["id"], "output_commit": output, "status": "success"}
            s["jobs"].append(job)
            return {"job": jid, "output_commit": output, "status": "success"}, "pps", (
                f'Ran review-notes · {jid} · {item["id"]} to {output}')
        if tool == "pps_inspect":
            job = _read(s["jobs"], args["job"], visible)
            return job, "pps", f'Inspected {job["id"]} · {job["status"]}'
        if any(a["status"] not in TERMINAL for a in s["agents"] if a["id"] in visible - {aid}):
            raise ValueError("Outstanding children")
        unresolved = [a["name"] for a in s["agents"]
                      if a["id"] in visible - {aid} and a["status"] != "completed"]
        if unresolved:
            actor.update(status="incomplete", result="Incomplete review. Check " + ", ".join(unresolved))
            return {"status": "incomplete"}, "decision", "Unresolved child work"
        actor.update(result=bounded(args["result"], 2048), status="completed")
        return {"status": "completed"}, "complete", f'Completed {actor["name"]}'

    def cancel(self, agent_id="a1"):
        """Trusted manager operation. Model requests still use the scoped cancel_agent tool."""
        def stop(state):
            actor = _find(state["agents"], agent_id)
            if actor["status"] in TERMINAL:
                return None
            _cancel_pending(state, actor)
            return {"agent_id": agent_id, "kind": "cancel", "tool": "cancel_agent",
                    "summary": f'Cancelled {actor["name"]}', "detail": "Manager stopped this branch."}
        return self.store._interrupt(self.run_id, stop)

    def _exhausted(self):
        def stop(state):
            root = state["agents"][0]
            if root["status"] in TERMINAL:
                return None
            _cancel_pending(state, root)
            root["status"] = "failed"
            return {"agent_id": root["id"], "kind": "decision", "summary": "Stopped tree",
                    "detail": "Shared turn budget exhausted."}
        self.store._interrupt(self.run_id, stop)
        return self.snapshot()

    def _direct(self, method, version, *args):
        """Direct host calls use the same reservation as model-driven turns."""
        with self.store.claim(self.run_id, version) as holder:
            if holder is None:
                raise RuntimeError("Stale or already claimed agent turn")
            return method(version, *args, lease=holder)

    def apply(self, version, call, *, lease=None):
        if lease is None:
            return self._direct(self.apply, version, call)
        current, state = self.store.load(self.run_id)
        if current != version:
            raise RuntimeError("Stale agent turn")

        def operate(*args):
            self.store.require_lease(self.run_id, version, lease)
            return self._operation(*args)

        result, event = self._transition(state, call, operate)
        self.store.commit(self.run_id, version, state, event, lease=lease)
        return result

    @staticmethod
    def simulate(state, call):
        """Advance a private working copy with local operations only."""
        return AgentTree._transition(state, call, AgentTree._simulate)

    @classmethod
    def _transition(cls, state, call, operate):
        actor = cls._next(state)
        if not actor:
            raise ValueError("No active agent")
        aid = actor["id"]
        if len(state["history"][aid]) >= MAX_STEPS:
            raise ValueError("Step budget exhausted")
        if not isinstance(call, dict) or set(call) != {"tool", "args", "reason"}:
            raise ValueError("Invalid call")
        tool, args = call["tool"], call["args"]
        reason = bounded(call["reason"], 240)
        if not reason.isprintable() or not isinstance(tool, str) or tool not in TOOLS:
            raise ValueError("Invalid tool or public reason")
        if not isinstance(args, dict) or set(args) != set(TOOLS[tool]):
            raise ValueError("Unexpected tool fields")
        for value in args.values():
            bounded(value, 8192)
        state["waiting"].pop(aid, None)
        actor["status"] = "running"
        result, kind, summary = operate(state, actor, tool, args)
        state["history"][aid].append(deepcopy(dict(call, result=result)))
        state["cursor"] = (state["agents"].index(actor) + 1) % len(state["agents"])
        event = {"agent_id": aid, "kind": kind, "summary": summary, "detail": reason,
                 "tool": tool}
        return result, event

    def fail(self, version, *, lease=None):
        if lease is None:
            return self._direct(self.fail, version)
        current, state = self.store.load(self.run_id)
        if version != current:
            raise RuntimeError("Stale agent turn")
        actor = self._next(state)
        if actor is None:
            raise ValueError("No active agent")
        _cancel_pending(state, actor)
        actor["status"] = "failed"
        self.store.commit(self.run_id, version, state, {
            "agent_id": actor["id"], "kind": "decision", "summary": "Stopped agent",
            "detail": "Invalid operation, provider failure or exhausted step budget."}, lease=lease)

    def run(self, model):
        while True:
            version, context = self.context()
            if context is None:
                return self.snapshot()
            try:
                claimed = self.store.acquire(self.run_id, version)
            except TurnBudgetExhausted:
                return self._exhausted()
            if claimed is None:
                return self.snapshot()
            try:
                self.store.require_lease(self.run_id, version, claimed)
                # Another attempt may have expired since the scheduler read this version.
                context["remaining"] = min(context["remaining"], self.store.remaining(self.run_id) + 1)
                if not context["remaining"]:
                    self.fail(version, lease=claimed)
                    continue
                try:
                    call = model.next_call(context)
                except (ValueError, RuntimeError, TypeError, OSError):
                    self.fail(version, lease=claimed)
                    continue
                try:
                    self.apply(version, call, lease=claimed)
                except (ValueError, TypeError):
                    self.fail(version, lease=claimed)
            except RuntimeError:
                # A peer may have cancelled the branch or taken over an expired turn.
                try:
                    self.store.require_lease(self.run_id, version, claimed)
                except RuntimeError:
                    return self.snapshot()
                raise
            finally:
                self.store.release(self.run_id, claimed)
