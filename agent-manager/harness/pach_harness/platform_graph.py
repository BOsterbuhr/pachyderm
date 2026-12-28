"""Read-only views of Manager dependencies from a single public state snapshot."""

from . import platform_model as model


def _latest(state, conversation):
    for run in state["runs"]:
        if run["conversation"] == conversation:
            return run
    raise model.Rejected("No run in this conversation. Start with a workflow or inline steps.")


def _view(state, conversation, nodes):
    """Levels describe dependencies, not actual dispatch order or PPS provenance."""
    online = state.get("broker", {}).get("online")
    available = {m["id"]: m["available"] for m in state.get("models", [])}
    result = dict(source="manager", conversation=conversation, worker_online=online, levels=[], nodes={})
    if "project" in state:
        result["project"] = state["project"]
    depth = {}
    for name, node in nodes.items():
        level = 1 + max((depth[parent] for parent in node["needs"]), default=-1)
        depth[name] = level
        if level == len(result["levels"]):
            result["levels"].append([])
        result["levels"][level].append(name)
        # Never project prompt data, branch literals or the entire deployment pin.
        summary = {key: node[key] for key in ("agent", "revision", "pipeline", "condition", "approval", "model")}
        summary["needs"] = list(node["needs"])
        summary["model_available"] = False if online is False else available.get(node["model"])
        summary["max_output_tokens"] = 0 if node["model"] == "builtin" else node["budget"]
        if "spec_commit" in node["pin"]:
            summary["spec_commit"] = node["pin"]["spec_commit"]
        result["nodes"][name] = summary
    return result


def preview(state, args):
    """Resolve a new turn with the Manager's graph and delegation rules, without admitting it."""
    model._fields(args, "conversation", "workflow steps")
    conversation = model._key(args["conversation"])
    model._check(not ("steps" in args and "workflow" in args), "Choose a workflow or inline steps.")
    origin = {}
    if "steps" in args:
        steps = model._steps(args["steps"])
    elif "workflow" in args:
        name = model._name(args["workflow"])
        workflow = next((w for w in state["workflows"] if w["name"] == name), None)
        model._check(workflow, "Workflow not found.")
        origin["workflow"] = name
        steps = model._steps(workflow["steps"])
    else:
        prior = _latest(state, conversation)
        origin["graph_from"] = prior["id"]
        steps = model._graph(prior)
    # A follow-up reuses the topology but binds current revisions. Only retry freezes them.
    result = _view(state, conversation, model._bind(state, steps))
    budget = sum(n["max_output_tokens"] for n in result["nodes"].values())
    return dict(result, preview=True, max_output_tokens=budget, **origin)


def _waiting(run, node, summary, online):
    if node["status"] == "awaiting_approval":
        summary["wait_reason"] = "human_approval"
    elif node["status"] == "waiting":
        blockers = [p for p in node["needs"] if run["nodes"][p]["status"] in model._ACTIVE | model._WAIT]
        if blockers:
            summary["blocked_by"] = blockers
        if run["status"] == "paused":
            summary["wait_reason"] = "paused"
        elif blockers:
            summary["wait_reason"] = "dependencies"
        elif online is False:
            summary["wait_reason"] = "worker_offline"
        elif summary["model_available"] is False:
            summary["wait_reason"] = "model_unavailable"
        else:
            summary["wait_reason"] = "scheduler"


def dag(state, args):
    """Show the recorded graph, optionally restricted to one step and all its ancestors."""
    model._fields(args, "conversation", "id step")
    conversation = model._key(args["conversation"])
    run = model._run(state, args["id"]) if "id" in args else _latest(state, conversation)
    model._check(run["conversation"] == conversation, "Run not found.")
    ordered = [spec["name"] for spec in model._graph(run)]
    if "step" in args:
        target = model._node(run, args["step"])
        selected = {target["name"]}
        for name in reversed(ordered):
            if name in selected:
                selected.update(run["nodes"][name]["needs"])
        ordered = [name for name in ordered if name in selected]
    nodes = {name: run["nodes"][name] for name in ordered}
    result = _view(state, conversation, nodes)
    result.update(id=run["id"], status=run["status"])
    if "retry_of" in run:
        result["retry_of"] = run["retry_of"]
    if "step" in args:
        result["step"] = args["step"]
    if state.get("console"):
        result["console"] = state["console"] + "#runs/" + run["id"] + ("/" + args["step"] if "step" in args else "")
    for name, node in nodes.items():
        summary = result["nodes"][name]
        for key in ("status", "attempt_id", "reused_from"):
            if key in node:
                summary[key] = node[key]
        _waiting(run, node, summary, result["worker_online"])
        # A recorded worker failure can also have a verified commit. It is not a usable output.
        if model._verified(node) and node.get("commit") and node.get("output_sha256"):
            summary.update(verified=True, commit=node["commit"], output_sha256=node["output_sha256"])
    return result
