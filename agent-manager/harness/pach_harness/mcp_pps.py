"""Additive native pipelines for a model-defined DAG. Only the host runs a step."""
import re

from . import chat_bridge
from .chat_persistent import Persistent, _encoded, _standby
from .chat_pps import _ID, _check, _objects, _repo


_ROLE = re.compile("[a-z]{1,16}")


def _prefix(cid):
    _check(type(cid) is str and _ID.fullmatch(cid))
    return f"mcp-{cid[:20]}-"


def name(cid, role):
    """Keep the worker name within the Kubernetes limit, including project and version."""
    _check(type(role) is str and _ROLE.fullmatch(role))
    return _prefix(cid) + role


class NativeRun(Persistent):
    """One input commit on a persistent, single-writer graph of fixed transforms."""

    def __init__(self, pipeline, graph):
        super().__init__(pipeline)
        _check(type(graph) is dict and 1 <= len(graph) <= 12)
        self.graph, self.ancestors = {}, {}
        for role, parents in graph.items():
            _check(type(role) is str and _ROLE.fullmatch(role) and role not in ("in", "input")
                   and type(parents) is list and all(type(p) is str and p in self.graph for p in parents)
                   and parents == sorted(set(parents)), "Invalid MCP pipeline dependency.")
            self.graph[role] = tuple(parents)
            self.ancestors[role] = set(parents).union(*(self.ancestors[p] for p in parents))
        self.ready = False

    def _prepare(self, cid, tid, repo, active, check):
        description = f"MCP conversation {cid} graph {repo}"
        names = {name(cid, role): role for role in [*self.graph, "in"]}
        prefix = _prefix(cid)
        existing = set()
        for row in _objects(self.p._call("list", "repo", "--raw")):
            ref = row.get("repo")
            _check(type(ref) is dict and type(ref.get("name")) is str)
            key = ref["name"]
            if not key.startswith(prefix):
                continue
            role = names.get(key)
            grants = row.get("auth_info")
            _check(role and role not in existing and ref == _repo(key) and type(grants) is dict
                   and type(grants.get("roles")) is list and "repoOwner" in grants["roles"]
                   and (role != "in" or row.get("description") == description),
                   "MCP repository ownership or graph identity changed.")
            existing.add(role)
        _check(not existing or "in" in existing, "Missing MCP input repository.")
        if existing:
            self._check_history(repo, tid)

        # An installed node's parents are immutable. New nodes may consume any
        # earlier step, but never modify its spec or reprocess a previous turn.
        previous = {}
        for role, parents in self.graph.items():
            sources = [name(cid, p) for p in parents] or [repo]
            worker = _standby(chat_bridge.worker_spec(name(cid, role), sources, role, cid,
                                                     f"MCP conversation {cid} step {role}"))
            self.specs[role] = worker
            if role in existing:
                pin, installed = self._inspect(worker, idle=True)
                _check(pin[0] == "1" and installed == worker and set(parents) <= existing,
                       "MCP pipeline definition changed.")
                self.pins[role] = pin
                previous[role] = worker
        self._install(previous, not existing, repo, description, check)

    def start(self, packet, check):
        _check(not self.specs and type(packet) is dict and "commit" not in packet and packet.get("outputs") == {})
        cid, tid, roles = (packet.get(key) for key in ("id", "turn_id", "active"))
        _check(all(type(v) is str and _ID.fullmatch(v) for v in (cid, tid))
               and type(roles) is list and roles and all(type(r) is str and r in self.graph for r in roles)
               and len(roles) == len(set(roles)) and all(self.ancestors[r] <= set(roles) for r in roles),
               "Each active MCP step requires its upstream steps.")
        commit = self._submit(packet, name(cid, "in"), check)
        self.ready = True
        return commit

    def step(self, role, check, compute):
        """Acknowledge and verify a single result. Never replay an ambiguous computation."""
        _check(self.ready and role in self.active and role not in self.nodes
               and self.ancestors[role] <= self.nodes.keys(), "MCP step is not ready.")
        self.ready = False
        outputs = {r: self.nodes[r] for r in self.ancestors[role]}
        expected = _encoded(dict(self.packet, outputs=outputs))
        with chat_bridge.exchange(self.packet["id"], role, self.commit, check, naming=name) as (packet, respond):
            _check(_encoded(packet) == expected and self._pin(self.specs[role]) == self.pins[role],
                   "MCP pipeline or upstream inputs changed.")
            check()
            node = compute()
            _check(type(node) is dict and node.get("id") == self.packet["turn_id"] + ":" + role)
            respond(node)
        self.verify(role, node)
        self.ready = True
        return node

    def abort(self):
        self.ready = False
        super().abort()
