"""One model-planned conversation graph with pinned revisions per dispatch round."""
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Event

from . import platform_chat_transform as worker
from .chat_bridge import worker_spec
from .chat_persistent import _TERMINAL, _encoded, _normalized, _standby
from .chat_pps import PipelineError, _check, _identity, _json, _objects, _repo
from .platform_config import CONFIG
from .platform_pps import _WRITER, _owned, _valid_id


# Only this exact M08 transform can be upgraded. Portable installs substitute
# the local Manager service name in the otherwise identical embedded command.
_M08 = "e423a9f3bea0d3530a36f0359a152d36595dcc5be8c60ddeff0e29632c540842"


def _role(name):
    return type(name) is str and re.fullmatch("[a-z][a-z0-9-]{0,15}", name) and not name.endswith("-")


def _inputs(spec):
    value = spec["input"]
    return [row["pfs"] for row in value.get("cross", [value])]


class Graph:
    """A new handle for each turn. Only the Manager can approve a dispatch."""

    def __init__(self, pps, cid):
        _check(_valid_id(cid) and pps.project == CONFIG.project, "Invalid conversation or publisher project.")
        self.p, self.cid = pps, cid
        self.prefix = f"chat-{cid[:16]}-"
        self.repos = {"planner": "turns-" + cid[:16], "dispatch": "gate-" + cid[:16]}
        self.owned = {v: f"Model conversation {cid} input {k}" for k, v in self.repos.items()}
        self.specs, self.pins, self.markers = {}, {}, {}
        self.verified = set()
        self.aborted = Event()

    def pipeline(self, name):
        _check(_role(name), "Invalid agent role.")
        return self.prefix + name

    def _spec(self, name, sources):
        pipeline = self.pipeline(name)
        label = f"Model conversation {self.cid} role {name}"
        spec = _standby(worker_spec(pipeline, sources, name, self.cid, label))
        spec["pipeline"]["project"]["name"] = self.p.project
        mounts = _inputs(spec)
        for mount in mounts:
            mount["project"] = self.p.project
        mode = "join"
        if name == "planner":
            mode = "planner"
        elif self.repos["dispatch"] in sources:
            # The planner and gate sort in this order. Keep a native provenance
            # edge but trigger this job only on the second (dispatch) commit.
            _check([m["repo"] for m in mounts] == [self.pipeline("planner"), self.repos["dispatch"]])
            mounts[0]["propagationSpec"] = {"never": True}
            mode = "gate"
        source = Path(worker.__file__).read_text(encoding="utf-8")
        if CONFIG.portable:
            spec["transform"]["image"] = CONFIG.image
            if CONFIG.selector:
                spec["schedulingSpec"] = {"nodeSelector": CONFIG.selector.copy()}
            else:
                del spec["schedulingSpec"]
            _check(source.count('"pam-manager"') == 1)
            source = source.replace('"pam-manager"', json.dumps(CONFIG.host))
        spec["transform"]["cmd"] = ["/usr/local/bin/python3", "-I", "-S", "-B", "-c", source,
                                    pipeline, mode, str(len(mounts))]
        return spec

    def _inspect(self, name, *, idle=False):
        pipeline = self.pipeline(name)
        info = _json(self.p._call("inspect", "pipeline", pipeline, "--raw"))
        version = info.get("version")
        _check(info.get("pipeline") == dict(name=pipeline, project=dict(name=self.p.project))
               and info.get("type") == "PIPELINE_TYPE_TRANSFORM" and not info.get("stopped")
               and type(version) is str and re.fullmatch("[1-9][0-9]{0,19}", version),
               "Missing or stopped model conversation pipeline.")
        if idle:
            _check(info.get("last_job_state") is None or info["last_job_state"] in _TERMINAL,
                   "Previous conversation job still running.")
        revision = _identity(info.get("spec_commit"), pipeline, "spec", project=self.p.project)
        return (version, revision), _normalized(info.get("effective_spec_json"))

    def _authorized(self, name, spec):
        # Derive the only previous spec we can rewire from its input repo
        # names. Check the entire command, owner marker and every other field.
        try:
            sources = [m["repo"] for m in _inputs(spec)]
            _check(all(type(s) is str for s in sources) and 1 <= len(sources) <= 8
                   and len(set(sources)) == len(sources))
            if name == "planner":
                _check(sources == [self.repos["planner"]])
            elif self.repos["dispatch"] not in sources:
                for source in sources:
                    role = source.removeprefix(self.prefix)
                    _check(source.startswith(self.prefix) and _role(role)
                           and role not in (name, "planner", "assistant"))
            expected = self._spec(name, sources)
            if expected != spec:
                source = spec["transform"]["cmd"][5]
                host = f"HTTPConnection({json.dumps(CONFIG.host)},"
                _check(type(source) is str and source.count(host) == 1, "Unexpected Manager host.")
                canonical = source.replace(host, 'HTTPConnection("pam-manager",')
                _check(sha256(canonical.encode()).hexdigest() == _M08, "Conversation pipeline definition changed.")
                expected["transform"]["cmd"][5] = source
                _check(expected == spec, "Conversation pipeline definition changed.")
        except (KeyError, TypeError, AttributeError, IndexError, UnicodeError):
            raise PipelineError("Invalid model conversation pipeline.") from None

    def _install(self, wanted):
        outputs = {self.pipeline(n): None for n in wanted}
        found = _owned(self.p, {**self.owned, **outputs})
        _check(self.owned.keys() <= found, "Missing conversation inputs.")
        _check(all(self.pipeline(n) in found for n in wanted if n in self.specs),
               "Missing previously pinned pipeline.")
        changes = []
        for name, spec in wanted.items():
            _check(not self.aborted.is_set(), "Conversation stopped.")
            previous = None
            if self.pipeline(name) in found:
                previous = self._inspect(name, idle=True)
                if name in self.specs:
                    _check(previous == (self.pins[name], self.specs[name]), "Pipeline changed between rounds.")
                self._authorized(name, previous[1])
                if previous[1] == spec:
                    self.pins[name] = previous[0]
                    continue
            verb = "update" if previous else "create"
            cmd = verb, "pipeline", "--file", "-"
            data = _encoded(spec)
            dry = _normalized(self.p._call(*cmd, "--dry-run", "--raw", data=data))
            _check(dry == (dict(spec, update=True) if previous else spec),
                   "Unexpected conversation pipeline defaults.")
            changes.append((name, previous, cmd, data))

        # Parents are reconciled first. Each new edge therefore points to a
        # role that no longer has dependencies on later roles in the old graph.
        for name, previous, cmd, data in changes:
            _check(not self.aborted.is_set(), "Conversation stopped.")
            if previous:
                _check(self._inspect(name) == previous, "Pipeline changed during provisioning.")
            self.p._call(*cmd, data=data)
            pin, current = self._inspect(name)
            old_version, old_revision = previous[0] if previous else ("0", None)
            _check(current == wanted[name] and int(pin[0]) == int(old_version) + 1 and pin[1] != old_revision,
                   "Could not verify conversation pipeline revision.")
            self.pins[name] = pin
        if "planner" in wanted:
            self.specs = wanted
        else:
            # A new specialist may precede a previously installed assistant.
            # Keep the published marker's order consistent with this plan.
            self.specs = {"planner": self.specs["planner"], **wanted}

    def install_root(self):
        _check(not self.specs)
        with _WRITER:
            _check(not self.aborted.is_set(), "Conversation stopped.")
            root = self.pipeline("planner")
            found = _owned(self.p, {**self.owned, root: None})
            _check(root not in found or self.owned.keys() <= found, "Missing conversation input.")
            for repo, description in self.owned.items():
                if repo not in found:
                    self.p._call("create", "repo", repo, "--description", description)
            self._install({"planner": self._spec("planner", [self.repos["planner"]])})

    def install(self, nodes):
        """Reconcile the full DAG after the planner or a fully verified round."""
        _check("planner" in self.verified and self.verified == self.specs.keys()
               and type(nodes) is list and 1 <= len(nodes) <= 9, "Expected a verified conversation round.")
        wanted = {}
        for i, node in enumerate(nodes):
            _check(type(node) is dict)
            name, needs = node.get("name"), node.get("needs")
            _check(_role(name) and name not in ("planner", "dispatch") and name not in wanted
                   and (name == "assistant") == (i == len(nodes) - 1)
                   and type(needs) is list and len(needs) <= 8
                   and all(_role(parent) for parent in needs) and len(set(needs)) == len(needs),
                   "Invalid role or dependencies.")
            if not needs or needs == ["planner"]:
                sources = [self.pipeline("planner"), self.repos["dispatch"]]
            else:
                _check(set(needs) <= wanted.keys(), "Invalid dependency order in conversation plan.")
                sources = [self.pipeline(parent) for parent in needs]
            wanted[name] = self._spec(name, sources)
        _check(self.specs.keys() - {"planner"} <= wanted.keys(), "Missing previously dispatched role.")
        with _WRITER:
            self._require("planner")
            self._install(wanted)
            self.verified = {"planner"}
            self.markers.pop("dispatch", None)

    def _require(self, name):
        _check(self._inspect(name) == (self.pins[name], self.specs[name]),
               "Conversation pipeline changed during the turn.")

    def submit(self, phase, packet):
        _check(phase in ("planner", "dispatch") and phase not in self.markers and type(packet) is dict
               and _valid_id(packet.get("turn")) and not {"commit", "active"}.intersection(packet)
               and "planner" in self.specs, "Invalid model conversation submission.")
        turn = packet["turn"]
        request = packet.get("round_id", turn)
        _check(_valid_id(request) and (phase == "dispatch" or "round_id" not in packet),
               "Invalid conversation round identifier.")
        repo = self.repos[phase]
        active = ["planner"]
        if phase == "dispatch":
            _check("planner" in self.verified and "assistant" in self.specs
                   and self.markers["planner"]["turn"] == turn)
            packet = dict(packet, planner_commit=self.markers["planner"]["commit"])
            active = [name for name in self.specs if name != "planner"]
        pipelines = [self.pipeline(n) for n in active]
        _encoded(dict(packet, active=pipelines, commit="0" * 32))
        with _WRITER:
            targets = {**self.owned, **{self.pipeline(n): None for n in self.specs}}
            _check(_owned(self.p, targets) == targets.keys(), "Missing conversation resources.")
            for name in self.specs:
                self._require(name)
            for row in _objects(self.p._call("list", "commit", repo, "--origin", "user", "--raw")):
                _identity(row.get("commit"), repo, project=self.p.project)
                desc = row.get("description")
                match = type(desc) is str and re.fullmatch("Model " + phase + " ([0-9a-f]{32})", desc)
                _check(match and match[1] != request and row.get("finished") and not row.get("error"),
                       "Repeated or unfinished conversation turn. Inspect the input commits.")
            _check(not self.aborted.is_set(), "Conversation stopped.")
            try:
                raw = self.p._call("start", "commit", repo + "@master", "--message", f"Model {phase} {request}")
                commit = raw.decode("ascii").strip()
                _check(_valid_id(commit))
                marker = dict(turn=turn, commit=commit, active=pipelines)
                self.markers[phase] = marker
                payload = _encoded({**packet, **marker})
                path = f"{repo}@{commit}:/turn.json"
                self.p._call("put", "file", path, "--file", "-", data=payload)
                self.p._call("finish", "commit", f"{repo}@{commit}")
                self.p._finished(repo, commit)
                _check(self.p._call("get", "file", path) == payload)
            except (PipelineError, UnicodeError):
                raise PipelineError(f"Submission unconfirmed. Inspect {repo} for turn {turn}.") from None
        if self.aborted.is_set():
            # Cancellation may have raced StartCommit. Close the input first
            # so a later turn never inherits a deliberately open commit.
            self.abort()
            raise PipelineError("Conversation stopped.")
        return commit

    def _verify_gate(self, name, commit, version, revision):
        # PPS JobInput sets the commit *set* on each mount. Direct provenance
        # resolves the real earlier planner head and the new gate independently.
        spec = self.specs[name]
        pipeline = self.pipeline(name)
        job = _json(self.p._call("wait", "job", f"{pipeline}@{commit}", "--raw"))
        inputs = [dict(pfs=dict(project=self.p.project, repo=m["repo"], repo_type="user", branch="master",
                                name=m["name"], glob="/turn.json", commit=commit)) for m in _inputs(spec)]
        inputs[0]["pfs"]["propagation_spec"] = {"never": True}
        _check(job.get("job") == dict(id=commit, pipeline=spec["pipeline"]) and job.get("finished")
               and job.get("state") == "JOB_SUCCESS" and job.get("pipeline_version") == version
               and job.get("data_processed") == job.get("data_total") == "1"
               and all(job.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered"))
               and _identity(job.get("output_commit"), pipeline, project=self.p.project) == commit
               and type(job.get("details")) is dict and job["details"].get("input") == dict(cross=inputs),
               "Conversation branch job did not verify.")
        provenance = self.p._finished(pipeline, commit).get("direct_provenance")
        expected = [(self.pipeline("planner"), "user", self.markers["planner"]["commit"]),
                    (self.repos["dispatch"], "user", commit), (pipeline, "spec", revision)]
        _check(type(provenance) is list and len(provenance) == len(expected)
               and all(any(type(p) is dict and p.get("repo") == _repo(repo, kind, project=self.p.project)
                           and p.get("id") == value for p in provenance) for repo, kind, value in expected),
               "Conversation branch provenance changed.")

    def verify(self, name, commit, text, files=None):
        phase = "planner" if name == "planner" else "dispatch"
        marker = self.markers.get(phase)
        _check(not self.aborted.is_set() and marker and marker["commit"] == commit
               and self.pipeline(name) in marker["active"]
               and type(text) is str and text.strip(), "Unexpected conversation result.")
        try:
            contents = worker.files(self.pipeline(name), marker, text, files)
        except ValueError:
            raise PipelineError("Invalid conversation artifacts.") from None
        self._require(name)
        version, revision = self.pins[name]
        if any(m["repo"] == self.repos["dispatch"] for m in _inputs(self.specs[name])):
            self._verify_gate(name, commit, version, revision)
        else:
            self.p._verify_job(self.specs[name], revision, commit, version)
        prefix = f"{self.pipeline(name)}@{commit}:/"
        if files is not None:
            expected = {"/" + key for key in contents if key.startswith("artifacts/")}
            for item in _objects(self.p._call("list", "file", prefix + "artifacts", "--raw")):
                ref = item.get("file")
                _check(type(ref) is dict and item.get("file_type") == "FILE"
                       and _identity(ref.get("commit"), self.pipeline(name), project=self.p.project) == commit
                       and type(ref.get("path")) is str and ref["path"] in expected,
                       "Unexpected conversation artifact.")
                expected.remove(ref["path"])
            _check(not expected, "Missing conversation artifact.")
        for filename, data in contents.items():
            _check(not self.aborted.is_set(), "Conversation stopped.")
            _check(self.p._call("get", "file", prefix + filename) == data, "Conversation output mismatch.")
        self._require(name)
        _check(not self.aborted.is_set(), "Conversation stopped.")
        self.verified.add(name)

    def abort(self):
        """Best effort only for pinned, unfinished jobs, never an entire pipeline."""
        self.aborted.set()
        for name, spec in list(self.specs.items()):
            marker = self.markers.get("planner" if name == "planner" else "dispatch")
            if not marker or name in self.verified or self.pipeline(name) not in marker["active"]:
                continue
            key = self.pipeline(name) + "@" + marker["commit"]
            try:
                job = _json(self.p._call("inspect", "job", key, "--raw"))
                if (job.get("job") == dict(id=marker["commit"], pipeline=spec["pipeline"])
                        and job.get("pipeline_version") == self.pins[name][0] and not job.get("finished")
                        and job.get("state") not in _TERMINAL):
                    self.p._call("stop", "job", key)
            except PipelineError:
                pass
