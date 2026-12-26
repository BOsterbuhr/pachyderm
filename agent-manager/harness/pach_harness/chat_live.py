"""Host broker for a single message in a persistent conversation DAG."""
from contextlib import contextmanager

from . import chat_bridge
from .chat_adapter import encode
from .chat_graph import live_name, validate_links
from .chat_persistent import Persistent
from .chat_pps import _check


class LiveTurn:
    def __init__(self, pipeline, turn, nodes, check, emit):
        self.pps = Persistent(pipeline)
        self.turn, self.nodes = turn, nodes
        self.check, self.emit = check, emit
        self.cid = turn["conversation_id"]
        self.links = {}

    def start(self, mapping, history, model):
        self.mapping = mapping
        self.packet = dict(id=self.cid, turn_id=self.turn["id"], active=list(mapping.values()),
                           outputs={}, model=model, mode=self.turn["mode"],
                           prompt=self.turn["prompt"], history=history)
        self.pps.start(self.packet, self.check)

    @contextmanager
    def step(self, key, data):
        role, commit = self.mapping[key], self.pps.commit
        name = live_name(self.cid, role)
        link = dict(project="pam-chat", pipeline=name, repo=name, path="/agent.json",
                    commit=commit, job=commit, verified=False)
        self.links[key] = link
        self.emit("start", key, dict(data, native=link))
        with chat_bridge.exchange(self.cid, role, commit, self.check) as (packet, respond):
            # Authorize only the exact bytes produced by verified upstream roles.
            # Siblings are independent even if the local model serves them serially.
            required = self.pps.ancestors[role] & self.pps.active
            _check(required <= self.pps.nodes.keys()
                   and all(self.mapping[parent] in required for parent in data["parents"]))
            outputs = {r: self.pps.nodes[r] for r in required}
            _check(encode(packet) == encode(dict(self.packet, outputs=outputs)),
                   "The native agent inputs differ from the verified conversation.")
            self.check()
            yield packet
            record = {k: v for k, v in self.nodes[key].items() if k != "native"}
            respond(record)
        self.pps.verify(role, record)
        self.emit("verified", key, {})

    def finish(self):
        self.pps.finish()
        validate_links(self.cid, self.turn["nodes"], self.links, complete=True)
        return "\n".join(f"Verified {v['pipeline']} @ {v['commit']} /output.txt" for v in self.links.values())
