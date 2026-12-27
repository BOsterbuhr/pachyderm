"""Single-writer native PPS graph and PFS turn history for one chat."""
from copy import deepcopy
from hashlib import sha256
import json
import re

from .chat_adapter import encode
from .chat_bridge import spec
from .chat_graph import live_name
from .chat_model import _ROLES
from .chat_pps import PipelineError, _ID, _PATH, _check, _identity, _json, _objects, _repo


_LAYERS = (("coordinator",), tuple(sorted(r.lower() for r in _ROLES)),
           ("python",), ("sandbox",), ("assistant",))
_ROLES_ALL = {role for layer in _LAYERS for role in layer}
_RESIDENT_LIMIT = 6
_LIVE_OUTPUT = re.compile(r"([a-z]+)-[a-f0-9]{8}-[a-f0-9]{12}")
_TERMINAL = {"JOB_SUCCESS", "JOB_FAILURE", "JOB_KILLED", "JOB_UNRUNNABLE"}


def _layout(cid, roles):
    """Retain unused roles as pass-throughs. Only specialists share a layer."""
    root = live_name(cid, "in")
    parents, upstream = [root], set()
    specs, ancestors = {}, {}
    for layer in _LAYERS:
        installed = [r for r in layer if r in roles]
        if installed:
            for role in installed:
                specs[role] = spec(root, parents, role, cid)
                ancestors[role] = upstream.copy()
            parents = sorted(live_name(cid, r) for r in installed)
            upstream.update(installed)
    return specs, ancestors


def _standby(worker):
    """Keep identical data and transform contracts when PPS scales a role to zero."""
    return dict(worker, autoscaling=True,
                resourceRequests=dict(worker["resourceRequests"], cpu=0.008, memory="64Mi"),
                sidecarResourceRequests=dict(worker["sidecarResourceRequests"], cpu=0.008, memory="64Mi"))


def _normalized(raw):
    # PPS may preserve an explicit false from the JSON merge patch.
    value = _json(raw)
    _check(type(value.get("autoscaling", False)) is bool)
    if value.get("autoscaling") is False:
        del value["autoscaling"]
    return value


def _encoded(packet):
    try:
        return encode(packet)
    except (ValueError, TypeError, RecursionError):
        raise PipelineError("Invalid or oversized conversation packet.") from None


class Persistent:
    """One submission, pinned to the graph versions active at StartCommit."""

    def __init__(self, p):
        self.p = p
        self.commit = None
        self.specs, self.pins, self.nodes = {}, {}, {}

    def _inventory(self, cid, description):
        names = {live_name(cid, r): r for r in _ROLES_ALL | {"in"}}
        existing, live = set(), set()
        for row in _objects(self.p._call("list", "repo", "--raw")):
            ref = row.get("repo")
            _check(type(ref) is dict and type(ref.get("name")) is str)
            name = ref["name"]
            # Conservatively count all live agent outputs across this project.
            # Root inputs, legacy pipelines and v2's 10-digit suffix do not count.
            match = _LIVE_OUTPUT.fullmatch(name)
            if match and match[1] in _ROLES_ALL and ref == _repo(name):
                live.add(name)
            if name in names:
                role = names[name]
                grants = row.get("auth_info")
                _check(role not in existing and ref == _repo(name) and type(grants) is dict
                       and type(grants.get("roles")) is list and "repoOwner" in grants["roles"]
                       and (role != "in" or row.get("description") == description),
                       "Conversation repository ownership or identity changed.")
                existing.add(role)
        _check(not existing or "in" in existing, "Missing conversation input repository.")
        return existing, max(0, _RESIDENT_LIMIT - len(live))

    def _check_history(self, repo, tid):
        """Never repeat a message, even after a lost reply or a graph change."""
        seen = set()
        for row in _objects(self.p._call("list", "commit", repo, "--origin", "user", "--raw")):
            _identity(row.get("commit"), repo)
            message = row.get("description")
            match = type(message) is str and re.fullmatch(r"Harness turn ([a-f0-9]{32}) [a-f0-9]{32}", message)
            _check(row.get("finished") and not row.get("error") and match and match[1] not in seen,
                   "Unexpected or unfinished input. Inspect the conversation commit.")
            _check(match[1] != tid, "This turn was already submitted. Inspect its original commit.")
            seen.add(match[1])

    def _inspect(self, expected, *, idle=False):
        name = expected["pipeline"]["name"]
        info = _json(self.p._call("inspect", "pipeline", name, "--raw"))
        version = info.get("version")
        _check(info.get("pipeline") == expected["pipeline"] and type(version) is str
               and re.fullmatch("[1-9][0-9]{0,19}", version)
               and info.get("type") == "PIPELINE_TYPE_TRANSFORM" and not info.get("stopped"),
               "Conversation pipeline is stopped or its definition has changed.")
        if idle:
            _check(info.get("last_job_state") is None or info["last_job_state"] in _TERMINAL,
                   "A previous conversation job is still running.")
        pin = version, _identity(info.get("spec_commit"), name, "spec")
        return pin, _normalized(info.get("effective_spec_json"))

    def _pin(self, expected):
        pin, actual = self._inspect(expected)
        _check(actual == expected, "Conversation pipeline definition changed.")
        return pin

    def _prepare(self, cid, tid, repo, active, check):
        description = f"Harness conversation {cid} graph {repo}"
        existing, slots = self._inventory(cid, description)
        create_input = "in" not in existing
        if not create_input:
            self._check_history(repo, tid)
            existing.remove("in")

        # Validate the entire installed graph before touching any pipeline. An
        # expansion may change only edges and their trusted adapter input count.
        previous, _ = _layout(cid, existing)
        self.specs, self.ancestors = _layout(cid, existing | active)
        # New roles take available resident slots in deterministic layer order.
        # Existing roles retain their exact profile, even across edge changes.
        new = [role for role in self.specs if role not in existing]
        for role in new[slots:]:
            self.specs[role] = _standby(self.specs[role])
        for role, old in previous.items():
            pin, installed = self._inspect(old, idle=True)
            if installed.get("autoscaling") is True:
                previous[role] = _standby(old)
                self.specs[role] = _standby(self.specs[role])
            _check(installed == previous[role], "Conversation pipeline definition changed.")
            self.pins[role] = pin
        self._install(previous, create_input, repo, description, check)

    def _install(self, previous, create_input, repo, description, check):
        """Preview the entire change before installing the pinned worker specs."""
        changes = []
        for role, desired in self.specs.items():
            if previous.get(role) == desired:
                continue
            check()
            action = "update" if role in previous else "create"
            command = (action, "pipeline", "--file", "-")
            # Always override project defaults, including for resident workers.
            data = _encoded({"autoscaling": False, **desired})
            preview = self.p._call(*command, "--dry-run", "--raw", data=data)
            # CreatePipelineV2 echoes the operation flag in the dry-run protobuf,
            # but stores just the effective user definition for InspectPipeline.
            expected = dict(desired, update=True) if action == "update" else desired
            _check(_normalized(preview) == expected, "Unexpected conversation pipeline defaults.")
            changes.append((role, desired, command, data))

        # Check cancellation before applying the approved expansion and again
        # before StartCommit. Do not cancel midway through rewiring its edges.
        check()
        if create_input:
            self.p._call("create", "repo", repo, "--description", description)
        for role, desired, command, data in changes:
            old_version, old_commit = self.pins.get(role, ("0", None))
            if role in previous:
                _check(self._pin(previous[role]) == self.pins[role])
            self.p._call(*command, data=data)
            version, revision = self._pin(desired)
            _check(int(version) == int(old_version) + 1 and revision != old_commit)
            self.pins[role] = version, revision

    def start(self, packet, check):
        _check(self.commit is None and type(packet) is dict and "commit" not in packet)
        cid, tid, roles = (packet.get(key) for key in ("id", "turn_id", "active"))
        _check(all(type(v) is str and _ID.fullmatch(v) for v in (cid, tid))
               and type(roles) is list and all(type(r) is str and r in _ROLES_ALL for r in roles)
               and "assistant" in roles and len(roles) == len(set(roles)) and packet.get("outputs") == {})
        return self._submit(packet, live_name(cid, "in"), check)

    def _submit(self, packet, repo, check):
        cid, tid = packet["id"], packet["turn_id"]
        self.active = set(packet["active"])
        _encoded(dict(packet, commit="0" * 32))
        self._prepare(cid, tid, repo, self.active, check)
        fingerprint = sha256(json.dumps(sorted(self.pins.items())).encode()).hexdigest()[:32]
        check()
        # Do not interrupt the start/upload/finish sequence for cancellation.
        try:
            raw = self.p._call("start", "commit", repo + "@master", "--message", f"Harness turn {tid} {fingerprint}")
            commit = raw.decode("ascii").strip()
            _check(_ID.fullmatch(commit))
            self.commit = packet["commit"] = commit
            self.packet = deepcopy(packet)
            payload = _encoded(self.packet)
            path = f"{repo}@{commit}:{_PATH}"
            self.p._call("put", "file", path, "--file", "-", data=payload)
            self.p._call("finish", "commit", f"{repo}@{commit}")
            self.p._finished(repo, commit)
            _check(self.p._call("get", "file", path) == payload)
        except (PipelineError, UnicodeError):
            raise PipelineError(f"Submission unconfirmed. Inspect {repo} for turn {tid} before retrying.") from None
        return commit

    def _output(self, role, node=None):
        expected = self.specs[role]
        version, revision = self.pins[role]
        self.p._verify_job(expected, revision, self.commit, version)
        prefix = f"{expected['pipeline']['name']}@{self.commit}:"
        turn = self.p._call("get", "file", prefix + _PATH)
        required = self.ancestors[role] & self.active
        _check(required <= self.nodes.keys())
        outputs = {r: self.nodes[r] for r in required}
        if node is not None:
            outputs[role] = node
            record = self.p._call("get", "file", prefix + "/agent.json")
            text = self.p._call("get", "file", prefix + "/output.txt")
            files = {"agent.json": record, "turn.json": turn, "output.txt": text}
            digest = "".join(sha256(data).hexdigest() + "  " + name + "\n" for name, data in files.items())
            _check(record == _encoded(node) and text == node["text"].encode()
                   and self.p._call("get", "file", prefix + "/digest.txt") == digest.encode())
        _check(turn == _encoded(dict(self.packet, outputs=outputs)))
        _check(self._pin(expected) == (version, revision))

    def verify(self, role, node):
        _check(self.commit and role in self.active and role not in self.nodes
               and type(node) is dict and type(node.get("id")) is str
               and node["id"].startswith(self.packet["turn_id"] + ":")
               and type(node.get("text")) is str and node["text"].strip())
        self._output(role, node)
        self.nodes[role] = deepcopy(node)

    def finish(self):
        _check(self.commit and self.nodes.keys() == self.active)
        for role in self.specs:
            if role not in self.active:
                self._output(role)

    def abort(self):
        """Best effort. Never stop a pipeline or target a different job set."""
        if not self.commit:
            return
        for role, pipeline in self.specs.items():
            if role in self.nodes:
                continue
            key = f"{pipeline['pipeline']['name']}@{self.commit}"
            try:
                job = _json(self.p._call("inspect", "job", key, "--raw"))
                if (job.get("job") == dict(id=self.commit, pipeline=pipeline["pipeline"])
                        and job.get("pipeline_version") == self.pins[role][0]
                        and not job.get("finished") and job.get("state") not in _TERMINAL):
                    self.p._call("stop", "job", key)
            except PipelineError:
                # Already-finished jobs and unavailable jobs must not mask the
                # original failure or prevent cancellation of another worker.
                continue
