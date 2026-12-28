"""Bounded read-only Manager views shared with the backward-compatible MCP client."""
import json
import re


_MAX = 32 << 10
_FILTERS = {"list_repos": "name", "list_pipelines": "pipeline agent", "list_jobs": "pipeline conversation id"}
VIEWS = frozenset((*_FILTERS, "overview", "preview_run", "dag"))


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


def _page(key, rows, offset):
    selected, size = [], 0
    for index, row in enumerate(rows):
        if index < offset:
            continue
        size += _size(row) + 2
        if len(selected) == 20 or size > _MAX - 128:
            if not selected:
                return {"error": "Record too large for MCP. Inspect it in Console."}
            return {key: selected, "next_offset": index}
        selected.append(row)
    return {key: selected}


def _pick(item, keys):
    return {k: item[k] for k in keys.split() if k in item}


def _pipelines(state):
    for agent in state["agents"]:
        pin = agent.get("pin", {})
        if not pin and "input_repo" not in agent and agent["status"] not in ("deploying", "failed"):
            continue
        name = agent["name"]
        pipeline = pin.get("pipeline", name if "input_repo" in agent else f"agent-{name}-v{agent['revision']}")
        yield dict(agent=name, pipeline=pipeline, input_repo=pin.get("repo", agent.get("input_repo", "in-" + pipeline)),
                   **_pick(agent, "revision kind status approval"), **_pick(pin, "version spec_commit"))


def _repos(state):
    for row in state.get("repos", []):
        yield dict(role="input", status="bound" if "pipeline" in row else row["status"],
                   **_pick(row, "name pipeline"))
    for agent in state["agents"]:
        pin = agent.get("pin")
        if not pin:
            continue
        pipeline = pin["pipeline"]
        if "input_repo" not in agent and "repo" in pin:
            yield dict(name=pin["repo"], role="input", status="bound", pipeline=pipeline)
        yield dict(name=pipeline, role="output", status="bound", pipeline=pipeline)


def _jobs(state):
    for run in state["runs"]:
        for step, node in run["nodes"].items():
            if node.get("commit") and not node.get("reused_from"):
                yield dict(id=run["id"], conversation=run["conversation"], step=step,
                           job=node["commit"], manager_status=node["status"],
                           **_pick(node, "agent revision pipeline attempt_id commit verified started_at finished_at"))


def project_view(state, action, args):
    """Only return allowlisted fields. Never include private journal data or message bodies."""
    from . import platform_graph, platform_model as model

    if action == "overview":
        model._fields(args)
        counts = {k: len(state[k]) for k in ("agents", "workflows", "runs", "events", "evaluations")}
        return dict(counts=counts, broker=state["broker"], models=state["models"],
                    project=state.get("project"), native_reads=state.get("native_reads") is True,
                    native_creation=state.get("native_creation") is True,
                    console=state.get("console", "http://localhost:4000/manager/"))
    if action == "preview_run":
        return platform_graph.preview(state, args)
    if action == "dag":
        return platform_graph.dag(state, args)

    model._check(action in _FILTERS)
    model._fields(args, optional="offset " + _FILTERS[action])
    offset = args.get("offset", 0)
    model._check(type(offset) is int and 0 <= offset < 2**53)
    filters = {k: v for k, v in args.items() if k != "offset"}
    for field, value in filters.items():
        if field == "id":
            model._check(type(value) is str and re.fullmatch("[0-9a-f]{32}", value), "Invalid run ID.")
        elif field == "conversation":
            model._key(value)
        elif field == "agent":
            model._name(value)
        else:
            model._check(type(value) is str and re.fullmatch("[a-z][a-z0-9-]{0,62}", value))
    key = action.removeprefix("list_")
    records = {"pipelines": _pipelines, "repos": _repos, "jobs": _jobs}[key](state)
    rows = (row for row in records if all(row.get(k) == v for k, v in filters.items()))
    return dict(_page(key, rows, offset), source="manager", project=state.get("project"))
