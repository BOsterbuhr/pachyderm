"""Derive the same immutable PPS graph for publication and Console link validation."""
from hashlib import sha256
import json
import re

from .chat_model import _ROLES

_ID = re.compile(r"[a-f0-9]{32}")
_STEPS = {"plan": ("Coordinator", "coordinator"), "answer": ("Assistant", "assistant"),
          "coder": ("Python agent", "python"), "sandbox": ("Python sandbox", "sandbox")}


def _require(condition):
    if not condition:
        raise ValueError("Invalid agent graph.")


def graph(cid, nodes):
    """Return topologically ordered steps, independent of prompt, turn ID and output."""
    _require(_ID.fullmatch(cid) and type(nodes) is list and 2 <= len(nodes) <= 9)
    tid, _, first = nodes[0]["id"].partition(":")
    _require(_ID.fullmatch(tid) and first == "input")
    steps = {}
    used = set()
    for index, node in enumerate(nodes[1:], 1):
        _require(node["id"].startswith(tid + ":"))
        kind = node["id"].removeprefix(tid + ":")
        if kind == "pipeline" and index == len(nodes) - 1:
            continue
        label = node["label"]
        if kind in ("s1", "s2", "s3"):
            _require(label in _ROLES)
            role = label.lower()
        else:
            _require(kind in _STEPS and _STEPS[kind][0] == label)
            role = _STEPS[kind][1]
        _require(kind not in steps and role not in used)
        used.add(role)
        parents = node["parents"]
        _require(type(parents) is list and 1 <= len(parents) <= 3 and len(set(parents)) == len(parents))
        keys = []
        for parent in parents:
            prefix, _, key = parent.partition(":")
            _require(prefix == tid and (key in steps or key == "input"))
            keys.append(key)
        _require("input" not in keys or len(keys) == 1)
        steps[kind] = (role, keys, node)
    _require(steps and list(steps)[-1] == "answer")
    _require({p for _, keys, _ in steps.values() for p in keys} == (set(steps) - {"answer"}) | {"input"})
    return steps


def agent_names(cid, nodes):
    steps = graph(cid, nodes)
    # A change of parents gets a new input branch instead of rerunning idle agents
    # or mutating a pipeline whose jobs may still be in flight.
    layout = {role: sorted("input" if p == "input" else steps[p][0] for p in parents)
              for role, parents, _ in steps.values()}
    key = sha256(json.dumps(["v2", cid, layout], sort_keys=True).encode()).hexdigest()[:10]
    return {kind: f"{role}-{cid[:8]}-{key}" for kind, (role, _, _) in steps.items()}


def live_name(cid, role):
    """The input and each role keep their own repo for the lifetime of a chat."""
    _require(type(cid) is str and _ID.fullmatch(cid) and type(role) is str and
             role in ({"in"} | {v[1] for v in _STEPS.values()} | {r.lower() for r in _ROLES}))
    return f"{role}-{cid[:8]}-{cid[8:20]}"


def _live_names(cid, nodes):
    names = {}
    for node in nodes:
        kind = node["id"].split(":")[-1]
        if kind in ("input", "pipeline"):
            continue
        if kind in ("s1", "s2", "s3"):
            _require(node["label"] in _ROLES)
            role = node["label"].lower()
        else:
            _require(kind in _STEPS and node["label"] == _STEPS[kind][0])
            role = _STEPS[kind][1]
        _require(kind not in names)
        names[kind] = live_name(cid, role)
    _require(len(set(names.values())) == len(names))
    return names


def validate_links(cid, nodes, links, *, complete=False):
    # Historical v2 links still refer to immutable per-topology pipelines.
    # Live graphs have links as soon as a step starts, before the final answer exists.
    current = _live_names(cid, nodes)
    if (type(links) is dict and current and all(type(links.get(k)) is dict and
            links[k].get("pipeline") == name for k, name in current.items())):
        names = current
        if complete:
            graph(cid, nodes)
    else:
        names = agent_names(cid, nodes)
    _require(type(links) is dict and set(links) == set(names))
    commits = set()
    for kind, name in names.items():
        link = links[kind]
        _require(type(link) is dict and link.get("project") == "pam-chat" and link.get("pipeline") == name
                 and link.get("repo") == name and link.get("path") == "/agent.json"
                 and type(link.get("verified", False)) is bool)
        commit = link.get("commit")
        _require(commit == link.get("job") and (commit is None or _ID.fullmatch(commit)))
        _require(not link.get("verified") or commit)
        _require(not complete or link.get("verified"))
        commits.add(commit)
    _require(len(commits) == 1)


def attach_links(cid, nodes, links, *, complete=False):
    validate_links(cid, nodes, links, complete=complete)
    for node in nodes:
        key = node["id"].split(":")[1]
        if key in links:
            node["native"] = dict(links[key])
