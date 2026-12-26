"""Host broker for a single message in a persistent conversation DAG."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager

from . import chat_bridge
from .chat_adapter import encode
from .chat_graph import live_name, validate_links
from .chat_persistent import Persistent
from .chat_pps import _check, _json


class _Verified(Exception):
    """Stop waiting for a replacement when the original PPS job finishes."""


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
        self._verify(role, record, packet)
        self.emit("verified", key, {})

    def _verify(self, role, record, packet):
        # Acknowledgement means the original transform wrote /pfs/out. PPS may
        # lose that datum before the output commit finishes, e.g. on lease loss.
        # Only a *new* transform can accept another connection. Never repeat an
        # invocation, retry an uncertain send or treat an ack as a verified job.
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(self.pps.verify, role, record)
            if not wait([job], timeout=20).done:
                def pending():
                    if job.done():
                        raise _Verified
                    self.check()
                try:
                    self._restore(role, record, packet, pending)
                except _Verified:
                    pass
            job.result()

    def _restore(self, role, record, packet, pending):
        pps = self.pps
        spec = pps.specs[role]
        ref = spec["pipeline"]["name"] + "@" + pps.commit
        with chat_bridge.exchange(self.cid, role, pps.commit, pending, _rebind=False) as (fresh, deliver):
            pending()
            _check(encode(fresh) == encode(packet), "The replacement datum has different inputs.")
            info = _json(pps.p._call("inspect", "job", ref, "--raw"))
            pending()
            _check(info.get("job") == dict(id=pps.commit, pipeline=spec["pipeline"])
                   and info.get("state") == "JOB_RUNNING" and not info.get("finished")
                   and info.get("pipeline_version") == pps.pins[role][0]
                   and pps._pin(spec) == pps.pins[role],
                   "The replacement datum no longer belongs to this job.")
            pending()
            deliver(record)

    def finish(self):
        self.pps.finish()
        validate_links(self.cid, self.turn["nodes"], self.links, complete=True)
        return "\n".join(f"Verified {v['pipeline']} @ {v['commit']} /output.txt" for v in self.links.values())
