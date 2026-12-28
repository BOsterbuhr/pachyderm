"""A reusable native pipeline for each immutable managed agent revision."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Lock

from . import platform_transform
from .chat_bridge import worker_spec
from .chat_persistent import _TERMINAL, _encoded, _standby
from .chat_pps import ChatPPS, PipelineError, _ID, _PATH, _check, _identity, _json, _objects, _repo
from .platform_config import CONFIG


# Single manager replica. Serialize only repository creation and input writes,
# leaving the actual agent jobs and their verification independent.
_WRITER = Lock()


def _valid_id(value):
    return type(value) is str and _ID.fullmatch(value)


def _named_resource(name):
    return (type(name) is str and re.fullmatch("[a-z][a-z0-9-]{0,23}", name)
            and not name.endswith("-") and not name.startswith(("agent-", "in-agent-")))


def _input_description(pps, name, identity):
    _check(pps.project == CONFIG.project and _named_resource(name) and _valid_id(identity),
           "Invalid managed input repository.")
    return f"Agent Manager input {name} {identity}"


def _owned(pps, descriptions):
    """Return only requested, owned user repos. A name collision is never absence."""
    found = set()
    for row in _objects(pps._call("list", "repo", "--raw")):
        ref = row.get("repo")
        _check(type(ref) is dict and type(ref.get("name")) is str)
        name = ref["name"]
        if name in descriptions:
            grants = row.get("auth_info")
            description = descriptions[name]
            _check(ref == _repo(name, project=pps.project) and name not in found and type(grants) is dict
                   and type(grants.get("roles")) is list and "repoOwner" in grants["roles"]
                   and (description is None or row.get("description") == description),
                   "Managed agent repository ownership or identity changed.")
            found.add(name)
    return found


class InputPreflightError(PipelineError):
    """No write has been attempted. The caller may retry this reservation."""


def provision_input(pps, name, identity, *, create):
    """Confirm an existing reservation, optionally issuing one create on first use."""
    _check(type(create) is bool, "Invalid input repository operation.")
    description = _input_description(pps, name, identity)
    wanted = {name: description}
    with _WRITER:
        try:
            exists = _owned(pps, wanted)
        except PipelineError as exc:
            if create:
                raise InputPreflightError(str(exc)) from None
            raise
        if exists:
            return
        _check(create, "Managed input repository is missing.")
        try:
            pps._call("create", "repo", name, "--description", description)
        except PipelineError:
            # The mutation may have committed. Never replay a lost acknowledgement.
            pass
        _check(_owned(pps, wanted), "Input repository creation unconfirmed.")


@contextmanager
def publisher(cli, source):
    """Freeze the validated profile across all checks and writes, even during Secret rotations."""
    if not CONFIG.portable:
        yield ChatPPS(cli, source), None
        return
    config = CONFIG.publisher(source.read_bytes())
    with TemporaryDirectory() as home:
        path = Path(home) / "config"
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(config))
        pps = ChatPPS(cli, path, project=CONFIG.project)
        info = _json(pps._run("inspect", "cluster", "--raw"))
        _check(info.get("deployment_id") == CONFIG.deployment and not info.get("paused")
               and not info.get("pending_restart"), "Pachyderm deployment mismatch or unavailable.")
        identity = pps._run("auth", "whoami").decode().splitlines()
        match = identity and re.fullmatch(r'You are "(robot:[A-Za-z0-9_.-]+)"', identity[0])
        _check(match, "The Manager requires a project writer robot.")
        robot = match[1]
        grants = pps._run("auth", "get", "project", CONFIG.project).decode().splitlines()
        _check(f"{robot}: [projectWriter]" in grants, "Expected a projectWriter grant for the publisher.")
        yield pps, CONFIG.binding(robot)


class Deployment:
    """PPS updates can stop old jobs. Install a distinct pipeline for each revision."""

    def __init__(self, pipeline, agent, revision, *, named=None):
        _check(type(agent) is str and re.fullmatch("[a-z][a-z0-9-]{0,23}", agent)
               and type(revision) is int and 1 <= revision <= 999999999, "Invalid managed agent revision.")
        self.p = pipeline
        self.named = named is not None
        if self.named:
            _check(type(named) is tuple and len(named) == 2 and revision == 1
                   and _named_resource(agent) and agent != named[0], "Invalid named pipeline.")
            self.name = agent
            self.repo, identity = named
            self.input_description = _input_description(pipeline, self.repo, identity)
            self.description = f"Agent Manager pipeline {agent} input {self.repo} {identity}"
        else:
            self.name = f"agent-{agent}-v{revision}"
            self.repo = "in-" + self.name
            self.description = f"Managed agent {agent} revision {revision}"
            self.input_description = self.description
        self.spec = _standby(worker_spec(self.name, [self.repo], agent, self.name, self.description))
        source = Path(platform_transform.__file__).read_text(encoding="utf-8")
        if CONFIG.portable:
            _check(pipeline.project == CONFIG.project, "Unexpected publisher project.")
            self.spec["pipeline"]["project"]["name"] = CONFIG.project
            self.spec["input"]["pfs"]["project"] = CONFIG.project
            self.spec["transform"]["image"] = CONFIG.image
            if CONFIG.selector:
                self.spec["schedulingSpec"] = {"nodeSelector": CONFIG.selector.copy()}
            else:
                del self.spec["schedulingSpec"]
            # Source bytes are part of the immutable PPS spec. Preserve the pilot's exact command.
            target = '"pam-manager"'
            _check(source.count(target) == 1, "Unrecognized transform destination.")
            source = source.replace(target, json.dumps(CONFIG.host))
        self.spec["transform"]["cmd"] = ["/usr/local/bin/python3", "-I", "-S", "-B", "-c", source, self.name]

    def _installed(self):
        wanted = {self.name: None, self.repo: self.input_description}
        found = _owned(self.p, wanted)
        if self.named:
            _check(self.repo in found, "Provision the managed input repository first.")
        else:
            _check(not found or found == wanted.keys(), "Incomplete managed agent deployment.")
        return self.name in found

    def _pin(self):
        _check(self._installed(), "Missing managed agent deployment.")
        return dict(pipeline=self.name, repo=self.repo, version="1", spec_commit=self.p._revision(self.spec))

    def _require(self, pin):
        expected = self._pin()
        _check(type(pin) is dict and (not self.named or pin.keys() == expected.keys())
               and all(pin.get(k) == v for k, v in expected.items()), "Managed agent deployment changed.")

    def deploy(self):
        with _WRITER:
            if not self._installed():
                create = ("create", "pipeline", "--file", "-")
                data = _encoded(self.spec)
                _check(_json(self.p._call(*create, "--dry-run", "--raw", data=data)) == self.spec,
                       "Unexpected managed agent pipeline defaults.")
                if self.named:
                    # A fresh subscription must never process pre-existing data,
                    # including incomplete commits and non-user origins.
                    history = self.p._call("list", "commit", self.repo, "--all", "--number", "1", "--raw")
                    _check(not history.strip(), "A new managed pipeline requires an empty input repository.")
                    try:
                        self.p._call(*create, data=data)
                    except PipelineError:
                        # Reconcile by checking the exact effective spec below.
                        pass
                else:
                    self.p._call("create", "repo", self.repo, "--description", self.description)
                    self.p._call(*create, data=data)
            return self._pin()

    def _check_history(self, attempt, revision):
        seen = set()
        for row in _objects(self.p._call("list", "commit", self.repo, "--origin", "user", "--raw")):
            _identity(row.get("commit"), self.repo, project=self.p.project)
            desc = row.get("description")
            match = type(desc) is str and re.fullmatch(r"Agent attempt ([0-9a-f]{32}) " + revision, desc)
            _check(match and match[1] not in seen and row.get("finished") and not row.get("error"),
                   "Unexpected or unfinished managed agent input.")
            _check(match[1] != attempt, "Agent attempt already submitted. Inspect its original commit.")
            seen.add(match[1])

    def start(self, packet, pin):
        _check(type(packet) is dict and _valid_id(packet.get("attempt_id")), "Invalid agent attempt.")
        attempt = packet["attempt_id"]
        payload = _encoded(packet)
        with _WRITER:
            self._require(pin)
            self._check_history(attempt, pin["spec_commit"])
            message = f"Agent attempt {attempt} {pin['spec_commit']}"
            try:
                raw = self.p._call("start", "commit", self.repo + "@master", "--message", message)
                commit = raw.decode("ascii").strip()
                _check(_valid_id(commit))
                path = f"{self.repo}@{commit}:{_PATH}"
                self.p._call("put", "file", path, "--file", "-", data=payload)
                self.p._call("finish", "commit", f"{self.repo}@{commit}")
                self.p._finished(self.repo, commit)
                _check(self.p._call("get", "file", path) == payload)
            except (PipelineError, UnicodeError):
                raise PipelineError(f"Submission unconfirmed. Inspect {self.repo} for attempt {attempt}.") from None
            return commit

    def verify(self, commit, pin, result):
        _check(_valid_id(commit) and type(result) is dict and type(result.get("text")) is str
               and result["text"].strip(), "Invalid managed agent result.")
        self._require(pin)
        self.p._verify_job(self.spec, pin["spec_commit"], commit, pin["version"])
        prefix = f"{self.name}@{commit}:/"
        files = {"agent.json": _encoded(result), "output.txt": result["text"].encode()}
        digest = ""
        for name, data in files.items():
            _check(self.p._call("get", "file", prefix + name) == data, "Managed agent output mismatch.")
            digest += sha256(data).hexdigest() + "  " + name + "\n"
        _check(self.p._call("get", "file", prefix + "digest.txt") == digest.encode(),
               "Managed agent digest mismatch.")
        self._require(pin)

    def abort(self, commit, pin):
        """Only stop this revision's matching nonterminal job. Never stop a pipeline."""
        try:
            _check(_valid_id(commit))
            self._require(pin)
            key = f"{self.name}@{commit}"
            job = _json(self.p._call("inspect", "job", key, "--raw"))
            if (job.get("job") == dict(id=commit, pipeline=self.spec["pipeline"])
                    and job.get("pipeline_version") == pin["version"]
                    and not job.get("finished") and job.get("state") not in _TERMINAL):
                self.p._call("stop", "job", key)
        except PipelineError:
            # Best effort. Don't obscure the original error or retry an ambiguous stop.
            pass
