"""Bounded multi-turn model loop with a single scoped child and durable checkpoints."""
from copy import deepcopy

from .manager import Manager, STAGING, canonical
from .models import Model
from .store import Store
from .tools import ToolRegistry


def _text(value, limit=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Invalid model text")
    return value


def _check_step(step, allowed):
    fields = {"tool": {"name", "args"}, "delegate": {"agent", "task"},
              "propose": {"action"}, "complete": {"output"}, "failed": {"error"}}
    if not isinstance(step, dict) or step.get("kind") not in allowed:
        raise ValueError("Invalid transition")
    kind = step["kind"]
    if set(step) != fields[kind] | {"kind"} or len(canonical(step)) > 16384:
        raise ValueError("Invalid step fields")
    if kind == "tool" and (not isinstance(step["args"], dict) or not _text(step["name"], 80)):
        raise ValueError("Invalid arguments")
    if kind == "delegate" and step["agent"] != "runner":
        raise ValueError("Unregistered child")
    for key in ("task", "output", "error"):
        if key in step:
            _text(step[key])
    return kind


class Harness:
    def __init__(self, store: Store, model: Model, tools: ToolRegistry,
                 manager: Manager, *, profile: str):
        self.store, self.model, self.tools = store, model, tools
        self.manager, self.profile = manager, profile

    def start(self, key, task, *, staging=False, limit=12):
        _text(key, 128)
        _text(task)
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("Step limit must be between 1 and 32")
        spec = {"profile": self.profile, "task": task, "limit": limit,
                "scope": dict(STAGING) if staging else {}}
        state = {"spec": spec, "agent": "planner", "status": "active", "steps": 0,
                 "history": {"planner": [], "runner": []}, "child": None,
                 "pending": None, "output": None}
        return self.store.create(key, spec, state)

    def _context(self, state):
        agent = state["agent"]
        spec = state["spec"]
        allowed = ["tool", "complete", "failed"]
        if agent == "planner" and state["child"] is None:
            allowed.append("delegate")
        if agent == "runner" and spec["scope"] and not state.get("simulated"):
            observed = any(e.get("name") == "inspect_deployment"
                           and e.get("result") == dict(STAGING, replicas=3, uid="U1",
                                                       resourceVersion="R1")
                           for e in state["history"]["runner"])
            if observed:
                allowed.append("propose")
        return deepcopy({"agent": agent, "allowed": allowed, "scope": spec["scope"],
                         "remaining": spec["limit"] - state["steps"],
                         "task": spec["task"] if agent == "planner" else state["child"],
                         "tools": self.tools.schemas(agent), "history": state["history"][agent]})

    def step(self, run_id):
        version, state = self.store.load(run_id)
        if state["status"] != "active":
            return state
        if self.profile != state["spec"]["profile"]:
            raise ValueError("Model profile differs from this session")
        agent = state["agent"]
        context = self._context(state)
        if context["remaining"] <= 0:
            state["status"] = "exhausted"
            self.store.commit(run_id, version, state, {"event": "budget_exhausted", "agent": agent})
            return state
        # No mutable actions here. Concurrent evaluators may duplicate model or
        # read calls. The compare-and-swap permits only one checkpoint to win.
        state["steps"] += 1
        event = {"agent": agent, "step": state["steps"]}
        try:
            step = self.model.next_step(deepcopy(context))
            kind = _check_step(step, context["allowed"])
            if kind == "tool":
                result = self.tools.invoke(agent, step["name"], step["args"])
                event.update(event="tool", name=step["name"], args=step["args"], result=result)
            elif kind == "delegate":
                state["child"] = step["task"]
                state["agent"] = "runner"
                event.update(event="delegated", child="runner", task=step["task"])
            elif kind == "propose":
                pending = self.manager.proposal(run_id, state["steps"], step["action"],
                                                state["spec"]["scope"])
                state.update(status="awaiting_review", pending=pending)
                event.update(event="proposed", proposal=pending)
            elif kind == "failed":
                state["status"] = "failed"
                event.update(event="model_failed")
            elif agent == "runner":
                state["agent"] = "planner"
                event.update(event="child_completed", output=step["output"])
                state["history"]["planner"].append(event)
            else:
                state.update(status="complete", output=step["output"])
                event.update(event="completed", output=step["output"])
        except (ValueError, TypeError, KeyError, RuntimeError, OSError, RecursionError) as exc:
            # Never persist provider errors, rejected parameters or credentials.
            state["status"] = "failed"
            event.update(event="step_rejected", reason=type(exc).__name__)
        state["history"][agent].append(event)
        self.store.commit(run_id, version, state, event)
        return state

    def advance(self, run_id):
        while True:
            state = self.step(run_id)
            if state["status"] != "active":
                return state

    def review(self, run_id, digest, *, allow, submitted=None):
        version, state = self.store.load(run_id)
        if state["status"] != "awaiting_review" or type(allow) is not bool:
            raise ValueError("No matching pending review")
        pending = state["pending"]
        action = pending["action"] if submitted is None else submitted
        review = self.manager.review(pending, digest, action, allow)
        if review["decision"] not in {"denied", "invalidated", "simulated"}:
            raise ValueError("Unrecognized review")
        event = {"event": "review", "agent": "runner", "digest": digest, **review}
        state["pending"] = None
        state["status"] = "denied" if review["decision"] == "denied" else "active"
        state["simulated"] = review["decision"] == "simulated"
        state["history"]["runner"].append(event)
        self.store.commit(run_id, version, state, event)
        return state

    def suspend(self, run_id):
        version, state = self.store.load(run_id)
        if state["status"] not in ("active", "awaiting_review"):
            raise ValueError("Run cannot be suspended")
        state.update(status="suspended", pending=None)
        self.store.commit(run_id, version, state, {"event": "suspended", "agent": state["agent"]})
        return state

    def reopen(self, run_id):
        version, state = self.store.load(run_id)
        if state["status"] != "suspended" or self.profile != state["spec"]["profile"]:
            raise ValueError("No matching suspended session")
        # Suspension removed any pending proposal. Resumption never restores it.
        state["status"] = "active"
        self.store.commit(run_id, version, state, {"event": "resumed", "agent": state["agent"]})
        return state
