"""Single-user Manager policy and state transitions. The caller serializes writes.

A scheduler must call advance and reserve the returned steps in one transaction.
An output becomes eligible as input only after the scheduler verifies its commit.
"""
from copy import deepcopy
from hashlib import sha256
import json
import re
from time import time
from uuid import uuid4

from . import mcp_agents, mcp_llm
from .platform_config import CONFIG


HUMAN = CONFIG.reviewer
CLIENT = "robot:manager-client"
_LANGUAGE = mcp_llm._ROLES if CONFIG.portable else mcp_llm.AGENTS
_CATALOG = {**_LANGUAGE, **mcp_agents.AGENTS}
_ACTIVE = {"dispatching", "executing", "verifying"}
_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_WAIT = {"waiting", "awaiting_approval"}


class Rejected(ValueError):
    """Fixed messages suitable for display at the API boundary."""


def _check(valid, message="Invalid Manager request."):
    if not valid:
        raise Rejected(message)


def _fields(args, required="", optional=""):
    keys = set(required.split())
    _check(type(args) is dict and keys <= args.keys() <= keys.union(optional.split()),
           "Missing or unexpected fields.")


def _name(value):
    _check(type(value) is str and re.fullmatch("[a-z][a-z0-9-]{0,23}", value),
           "Use a lowercase name starting with a letter, up to 24 letters, digits or hyphens.")
    return value


def _key(value):
    _check(type(value) is str and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value),
           "Use a short identifier of up to 64 letters, digits, hyphens or underscores.")
    return value


def _text(value, limit, allow_empty=False):
    _check(type(value) is str and len(value) <= limit and (allow_empty or value.strip())
           and not re.search(r"[\x00\ud800-\udfff]", value), "Missing, invalid or oversized text.")
    return value


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def event(state, actor, action, detail, run_id=None):
    row = dict(at=time(), actor=actor, action=action, detail=detail)
    if run_id:
        row["run_id"] = run_id
    state["events"].insert(0, row)


def _revision(actor, args, revision):
    _fields(args, "name kind", "description instructions approval budget delegates")
    kind = args["kind"]
    _check(type(kind) is str and kind in _CATALOG, "Choose a catalog agent kind.")
    llm = kind in mcp_llm.AGENTS
    instructions = _text(args.get("instructions", ""), 1000, True)
    _check(llm or not instructions.strip(), "Only language agents support custom instructions.")
    approval, budget = args.get("approval", False), args.get("budget", 512)
    _check(type(approval) is bool and type(budget) is int and 64 <= budget <= 512,
           "Use a boolean approval flag and a token budget of 64 to 512.")
    delegates = args.get("delegates", ["*"])
    _check(type(delegates) is list and len(delegates) <= 12, "Use a list of up to 12 delegates.")
    if delegates != ["*"]:
        for name in delegates:
            _name(name)
        _check(len(set(delegates)) == len(delegates), "Duplicate delegate.")
    return dict(name=_name(args["name"]), revision=revision, kind=kind,
                model=CONFIG.model if llm else "builtin",
                description=_text(args.get("description", ""), 1000, True) or _CATALOG[kind],
                instructions=instructions if llm else "", approval=approval, budget=budget,
                delegates=delegates.copy(), owner=actor, status="draft", created_at=time())


def seed():
    state = dict(agents=[], runs=[], memory=[], workflows=[], events=[], evaluations=[])
    for name in _CATALOG:
        item = _revision("system", dict(name=name, kind=name), 1)
        item["status"] = "deploying"
        state["agents"].insert(0, item)
    return state


def agent(state, name, revision):
    _name(name)
    _check(type(revision) is int, "Invalid revision.")
    for item in state["agents"]:
        if item["name"] == name and item["revision"] == revision:
            return item
    raise Rejected("Agent revision not found.")


def _run(state, run_id):
    _check(type(run_id) is str and re.fullmatch("[0-9a-f]{32}", run_id), "Invalid run ID.")
    for run in state["runs"]:
        if run["id"] == run_id:
            return run
    raise Rejected("Run not found.")


def _node(run, name):
    _check(_name(name) in run["nodes"], "Unknown step.")
    return run["nodes"][name]


def _revoke(node):
    node.pop("approved_by", None)
    node.pop("_approval", None)


def _stop(state, run, status, reason):
    now = time()
    run.update(status=status, finished_at=now)
    if reason:
        run["error"] = reason
    for node in run["nodes"].values():
        if node["status"] in _WAIT | _ACTIVE:
            _revoke(node)
            node.update(status="unknown" if node["status"] in _ACTIVE else "cancelled", finished_at=now)
    event(state, "system", status, reason or status, run["id"])


def _lifecycle(state, actor, action, args):
    _fields(args, "name revision")
    item = agent(state, **args)
    current = item["status"]
    _check(current != "retired", "Retired revisions cannot be changed.")
    if action == "deploy_agent":
        _check(actor == HUMAN or (item["owner"] == actor and current != "suspended"),
               "Only the owner can deploy this revision.")
        if current in {"deployed", "deploying"}:
            return item
        item.pop("error", None)
        item["status"] = "deploying"
    else:
        if action == "suspend_agent":
            _check(current in {"deployed", "suspended"}, "Only a deployed agent can be suspended.")
            item["status"] = "suspended"
        else:
            item["status"] = "retired"
        for run in state["runs"]:
            if run["status"] in _TERMINAL or not any(
                    n["agent"] == item["name"] and n["revision"] == item["revision"]
                    for n in run["nodes"].values()):
                continue
            if item["status"] == "retired":
                _stop(state, run, "interrupted", "Pinned revision retired.")
            else:
                run["status"] = "paused"
                for node in run["nodes"].values():
                    if node["status"] in _WAIT:
                        _revoke(node)
                event(state, "system", "paused", "Pinned revision suspended.", run["id"])
    event(state, actor, action, f'{item["name"]} v{item["revision"]}')
    return item


def _steps(raw):
    _check(type(raw) is list and 1 <= len(raw) <= 12, "Use 1 to 12 workflow steps.")
    pending = {}
    for spec in raw:
        _fields(spec, "name agent", "needs condition match")
        name, needs = _name(spec["name"]), spec.get("needs", [])
        _check(name not in pending, "Step names must be unique.")
        _check(type(needs) is list and len(needs) <= 4, "Use up to four dependencies per step.")
        for parent in needs:
            _name(parent)
        _check(len(needs) == len(set(needs)), "Duplicate dependency.")
        condition = spec.get("condition", "success")
        _check(condition in ("success", "failure", "always", "contains")
               and (needs or condition in ("always", "success")), "Invalid step condition.")
        match = _text(spec.get("match", ""), 512, True)
        _check(bool(match) == (condition == "contains"), "Only contains conditions require a match.")
        pending[name] = dict(name=name, agent=_name(spec["agent"]), needs=needs.copy(),
                             condition=condition, match=match)
    ordered = {}
    while pending:
        ready = [name for name, s in pending.items() if ordered.keys() >= set(s["needs"])]
        _check(ready, "Dependency cycle or unknown parent.")
        for name in ready:
            ordered[name] = pending.pop(name)
    return list(ordered.values())


def _graph(run):
    # JSONB can reorder keys. Rebuild the topological order from the named edges.
    return _steps([{k: node[k] for k in ("name", "agent", "needs", "condition", "match")}
                   for node in run["nodes"].values()])


def _deployed(state, node):
    item = agent(state, node["agent"], node["revision"])
    return item["status"] == "deployed" and item.get("pin") == node["pin"]


def _bind(state, steps, prior=None):
    nodes = {}
    for spec in steps:
        name, target = spec["name"], spec["agent"]
        if prior:
            old = prior["nodes"][name]
            _check(_deployed(state, old), "Pinned revision unavailable or changed.")
            item = agent(state, target, old["revision"])
        else:
            item = next((a for a in state["agents"] if a["name"] == target and a["status"] == "deployed"), None)
            _check(item and item.get("pin", {}).get("pipeline"), "Deploy every workflow agent first.")
        for parent in spec["needs"]:
            source = nodes[parent]
            allowed = agent(state, source["agent"], source["revision"])["delegates"]
            _check("*" in allowed or target in allowed, "Delegation denied by a parent revision.")
        node = dict(spec, status="waiting", pipeline=item["pin"]["pipeline"], pin=item["pin"].copy())
        for field in ("revision", "kind", "model", "instructions", "budget", "approval"):
            node[field] = item[field]
        nodes[name] = node
    return nodes


def _memory(state, conversation):
    values = {}
    for row in state["memory"]:
        if row["conversation"] == conversation:
            values.setdefault(row["key"], row["value"])
    return values


def _snapshot(values):
    text = "\n".join(f"{k}: {values[k]}" for k in sorted(values))
    _check(len(text) <= 1000, "Conversation memory may contain up to 1000 characters.")
    return text


def _verified(node):
    return node["status"] == "completed" and node.get("verified") is True and bool(node.get("text"))


def _reuse(prior, nodes, step):
    _node(prior, step)
    rerun = {step}
    for name, node in nodes.items():  # topologically sorted by _bind
        if name in rerun or rerun.intersection(node["needs"]):
            rerun.add(name)
            continue
        old = prior["nodes"][name]
        _check(_verified(old) or old["status"] == "skipped",
               "Unverified step outside this branch. Retry the entire run.")
        nodes[name] = dict(deepcopy(old), reused_from=prior["id"])


def _admit(state, actor, action, args):
    prior = None
    if action == "retry":
        _fields(args, "id request_id", "step")
        prior = _run(state, args["id"])
        conversation = prior["conversation"]
    elif action == "create_job":
        _fields(args, "pipeline conversation request_id message")
        conversation = _key(args["conversation"])
    else:
        _fields(args, "conversation request_id message", "workflow steps")
        conversation = _key(args["conversation"])
    request_id = _key(args["request_id"])
    fingerprint = _digest([actor, action, args])
    history = [r for r in state["runs"] if r["conversation"] == conversation]
    for run in history:
        if run["request_id"] == request_id:
            _check(fingerprint == run["_request"], "Request ID already used for a different request.")
            return run
    if prior:
        _check(prior["status"] in _TERMINAL, "Finish or cancel the run before retrying.")
        message, memory, steps = prior["message"], prior["memory"], _graph(prior)
    else:
        _check(not ("steps" in args and "workflow" in args), "Choose a workflow or inline steps.")
        message = _text(args["message"], 4000)
        memory = _snapshot(_memory(state, conversation))
        if action == "create_job":
            # A caller naming a PPS pipeline selected an exact revision. Never
            # substitute a more recent deployment of the same agent.
            pipeline = _text(args["pipeline"], 63)
            selected = [a for a in state["agents"] if a["status"] == "deployed"
                        and a.get("pin", {}).get("pipeline") == pipeline]
            _check(len(selected) == 1, "Select a deployed pipeline from list_pipelines.")
            steps = _steps([dict(name="job", agent=selected[0]["name"])])
        elif "steps" in args:
            steps = _steps(args["steps"])
        elif "workflow" in args:
            name = _name(args["workflow"])
            steps = next((deepcopy(w["steps"]) for w in state["workflows"] if w["name"] == name), None)
            _check(steps, "Workflow not found.")
        else:
            _check(history, "Choose a workflow or steps for the first message.")
            steps = _graph(history[0])
    nodes = _bind(dict(state, agents=selected) if action == "create_job" else state, steps, prior)
    run = dict(id=uuid4().hex, owner=actor, conversation=conversation, request_id=request_id,
               message=message, memory=memory, nodes=nodes, created_at=time(), status="queued",
               _request=fingerprint)
    if prior:
        run["retry_of"] = prior["id"]
        if "step" in args:
            _reuse(prior, nodes, args["step"])
    state["runs"].insert(0, run)
    event(state, actor, action, conversation, run["id"])
    advance(state, run)
    return run


def _condition(node, parents):
    if node["condition"] == "always":
        return True
    if node["condition"] == "failure":
        return any(p["status"] == "failed" for p in parents)
    if not all(_verified(p) for p in parents):
        return False
    return node["condition"] != "contains" or any(node["match"] in p["text"] for p in parents)


def _scope(run, node):
    inputs = [{k: run["nodes"][name].get(k) for k in (
        "name", "agent", "revision", "pipeline", "attempt_id", "commit", "output_sha256",
        "status", "verified", "text", "error"
    )} for name in node["needs"]]
    spec = {k: v for k, v in node.items() if k not in ("approved_by", "_approval", "status")}
    return _digest([run["id"], run["conversation"], run["request_id"], run["message"], run["memory"], spec, inputs])


def advance(state, run):
    """Settle reachable conditions and return eligible work without reserving it."""
    if run["status"] in _TERMINAL or run["status"] == "paused":
        return []
    nodes = run["nodes"]
    for node in nodes.values():
        if node["status"] in {"unknown", "cancelled"} or (node["status"] == "completed" and not _verified(node)):
            _stop(state, run, "interrupted", "Unconfirmed step result.")
            return []
        if not _deployed(state, node):
            _stop(state, run, "interrupted", "Pinned revision unavailable or changed.")
            return []
    ready = []
    for spec in _graph(run):
        name = spec["name"]
        node = nodes[name]
        if node["status"] not in _WAIT:
            continue
        parents = [nodes[p] for p in node["needs"]]
        if any(p["status"] in _ACTIVE | _WAIT for p in parents):
            continue
        if not _condition(node, parents):
            node.update(status="skipped", finished_at=time())
            event(state, "system", "skipped", name, run["id"])
        elif node["approval"] and (node.get("approved_by") != HUMAN or node.get("_approval") != _scope(run, node)):
            _revoke(node)
            if node["status"] != "awaiting_approval":
                node["status"] = "awaiting_approval"
                event(state, "system", "awaiting_approval", name, run["id"])
        else:
            node["status"] = "waiting"
            ready.append(name)
    statuses = {node["status"] for node in nodes.values()}
    if _ACTIVE.intersection(statuses):
        run["status"] = "running"
    elif ready:
        run["status"] = "running" if statuses - _WAIT else "queued"
    elif "awaiting_approval" in statuses:
        run["status"] = "awaiting_approval"
    elif "waiting" in statuses:
        _stop(state, run, "interrupted", "Unable to resolve step dependencies.")
    else:
        run.update(status="failed" if "failed" in statuses else "completed", finished_at=time())
        event(state, "system", run["status"], run["conversation"], run["id"])
    return ready


def _control(state, actor, action, args):
    _fields(args, "id step" if action in ("approve", "deny") else "id")
    run = _run(state, args["id"])
    _check(run["status"] not in _TERMINAL, "Run is already terminal.")
    if action == "pause":
        run["status"] = "paused"
    elif action == "resume":
        _check(run["status"] == "paused", "Run is not paused.")
        _check(all(_deployed(state, n) for n in run["nodes"].values()), "Pinned revision unavailable or changed.")
        run["status"] = "queued"
    elif action == "cancel":
        _stop(state, run, "cancelled", "")
    else:
        node = _node(run, args["step"])
        _check(run["status"] != "paused" and node["status"] == "awaiting_approval" and node["approval"],
               "Step is not awaiting approval.")
        if action == "approve":
            node.update(approved_by=actor, _approval=_scope(run, node), status="waiting")
        else:
            _stop(state, run, "cancelled", "Approval denied.")
    event(state, actor, action, args.get("step", run["conversation"]), run["id"])
    advance(state, run)
    return run


def _resource_name(value):
    name = _name(value)
    _check(not name.startswith(("agent-", "in-agent-")) and not name.endswith("-"),
           "Use a non-reserved resource name without a trailing hyphen.")
    return name


def _create_repo(state, actor, args):
    _fields(args, "name")
    name = _resource_name(args["name"])
    _check(not any(a.get("input_repo") and a["name"] == name for a in state["agents"]),
           "A pipeline already reserves this name.")
    repos = state.setdefault("repos", [])
    for row in repos:
        if row["name"] == name:
            _check(row["owner"] == actor, "Repository name reserved.")
            if row["status"] == "preflight_failed":
                row["status"] = "creating"
                event(state, actor, "retry_repo", name)
            if row["status"] == "unconfirmed":
                # Reconcile the original identity only. Never repeat an uncertain write.
                row["status"] = "checking"
                event(state, actor, "check_repo", name)
            return row
    row = dict(name=name, owner=actor, status="creating", created_at=time(), _identity=uuid4().hex)
    repos.insert(0, row)
    event(state, actor, "create_repo", name)
    return row


def _create_pipeline(state, actor, args):
    _fields(args, "name input_repo kind", "description instructions approval budget delegates")
    name, source = _resource_name(args["name"]), _resource_name(args["input_repo"])
    item = _revision(actor, {k: v for k, v in args.items() if k != "input_repo"}, 1)
    fingerprint = _digest([actor, args])
    for old in state["agents"]:
        if old["name"] == name and old["revision"] == 1:
            _check(old.get("_definition") == fingerprint,
                   "Agent or pipeline name already reserved for another definition.")
            return old
    repos = {r["name"]: r for r in state.get("repos", [])}
    _check(name not in repos, "Pipeline output name conflicts with an input repo.")
    repo = repos.get(source)
    _check(repo and repo["owner"] == actor and repo["status"] == "ready",
           "Create a dedicated input repo and wait for ready in list_repos.")
    _check("pipeline" not in repo, "This input repo is already bound to a pipeline.")
    # One /turn.json packet addresses one immutable managed transform.
    repo.update(pipeline=name, status="bound")
    item.update(input_repo=source, _repo_id=repo["_identity"], _definition=fingerprint, status="deploying")
    state["agents"].insert(0, item)
    event(state, actor, "create_pipeline", name)
    return item


def apply(state, actor, action, args):
    """Apply one authenticated command under the caller's transaction lock."""
    _check(actor in (HUMAN, CLIENT), "Unauthorized identity.")
    _check(type(action) is str and type(args) is dict)
    if action in ("approve", "deny", "suspend_agent", "retire_agent"):
        _check(actor == HUMAN, "A human reviewer is required.")
    if action in ("state", "list_agents"):
        _fields(args)
        return state if action == "state" else dict(agents=state["agents"])
    if action == "inspect":
        _fields(args, "id")
        return _run(state, args["id"])
    if action == "create_repo":
        return _create_repo(state, actor, args)
    if action == "create_pipeline":
        return _create_pipeline(state, actor, args)
    if action == "create_agent":
        name = _name(args.get("name"))
        previous = [a for a in state["agents"] if a["name"] == name]
        _check(actor == HUMAN or all(a["owner"] == actor and a["status"] not in ("suspended", "retired")
                                     for a in previous), "Agent name is reserved.")
        item = _revision(actor, args, len(previous) + 1)
        state["agents"].insert(0, item)
        event(state, actor, action, f'{name} v{item["revision"]}')
        return item
    if action in ("deploy_agent", "suspend_agent", "retire_agent"):
        return _lifecycle(state, actor, action, args)
    if action == "workflow":
        _fields(args, "name steps")
        name = _name(args["name"])
        _check(all(w["name"] != name for w in state["workflows"]), "Workflow name already exists.")
        steps = _steps(args["steps"])
        _bind(state, steps)
        row = dict(name=name, steps=steps, created_at=time())
        state["workflows"].insert(0, row)
        event(state, actor, action, name)
        return row
    if action in ("run", "retry", "create_job"):
        return _admit(state, actor, action, args)
    if action in ("pause", "resume", "cancel", "approve", "deny"):
        return _control(state, actor, action, args)
    if action == "memory":
        _fields(args, "conversation key value")
        conversation, key, value = _key(args["conversation"]), _key(args["key"]), _text(args["value"], 512)
        values = _memory(state, conversation)
        values[key] = value
        _snapshot(values)
        revision = 1 + sum(1 for m in state["memory"] if m["conversation"] == conversation and m["key"] == key)
        row = dict(conversation=conversation, key=key, value=value, revision=revision, created_at=time())
        state["memory"].insert(0, row)
        event(state, actor, action, f"{conversation}/{key} v{revision}")
        return row
    if action == "evaluate":
        _fields(args, "run_id step expected")
        run = _run(state, args["run_id"])
        node = _node(run, args["step"])
        _check(_verified(node), "Evaluation requires a verified output.")
        expected = _text(args["expected"], 512)
        row = dict(id=uuid4().hex, run_id=run["id"], step=node["name"], expected=expected,
                   passed=expected in node["text"], created_at=time())
        state["evaluations"].insert(0, row)
        event(state, actor, action, node["name"], run["id"])
        return row
    if action == "compare":
        _fields(args, "left right")
        return dict(left=_run(state, args["left"]), right=_run(state, args["right"]))
    if action == "impact":
        _fields(args, "name revision")
        agent(state, **args)
        return dict(runs=[r for r in state["runs"] if any(
            n["agent"] == args["name"] and n["revision"] == args["revision"] for n in r["nodes"].values())])
    raise Rejected("Unknown Manager action.")
