"""Trusted, single-writer Pachyderm 2.12.2 transport for the local synthetic pilot."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading

from . import pach_auth


class PachError(RuntimeError):
    """A failed command or an unverified PFS/PPS response."""


_TASKS = "tasks"
_PIPELINE = "review-notes"
_TASK = "/task.json"
_REPORT = "/report.md"
_MAX_REPORT = 16 * 1024
_MAX_EVIDENCE = 64 * 1024
_MAX_PACKET = 32 * 1024
_PILOT = "grpc://127.0.0.1:30650"
_PROJECT = re.compile(r"pam-[a-z0-9-]{0,27}[a-z0-9]")
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bbearer\s+\S+|"
    r"""\b(?:api[-_]?key|password|private[-_]?key|access[-_]?token|secret|token)["']?\s*[:=]""",
    re.IGNORECASE,
)


def _require(condition, message):
    if not condition:
        raise PachError(message)


def _id(value):
    _require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value), "Invalid PFS commit ID")
    return value


def _object(value):
    _require(isinstance(value, dict), "Expected a Pachyderm object")
    return value


def _json(raw):
    # list file --raw concatenates the objects without separators. Requiring
    # precisely one JSON object rejects both an empty list and a second file.
    try:
        return _object(json.loads(raw))
    except (TypeError, ValueError, RecursionError):
        raise PachError("Expected one Pachyderm JSON object") from None


def _encode(payload):
    try:
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True,
                         separators=(",", ":")).encode()
        _require(_json(raw) == payload, "Expected JSON types")
        return raw
    except (TypeError, ValueError, RecursionError):
        raise PachError("Invalid task JSON") from None


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _check_text(text):
    _require(not _CREDENTIAL.search(text), "Remove potential credentials before publication")


def _evidence_repo(agent_id):
    _require(isinstance(agent_id, str) and re.fullmatch(r"a(?:[1-9]|10)", agent_id),
             "Invalid evidence owner")
    return f"evidence-{agent_id}"


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class RobotCredentials:
    """An operator-issued session for one project on the trusted pilot forward.

    Load once on the host. Construct a fresh client for rotation. Native grants
    remain the server's responsibility. Never put this object in a task or log.
    """

    project: str
    deployment_id: str
    principal: str
    session_token: str

    def __post_init__(self):
        _require(all(type(v) is str for v in (self.project, self.deployment_id,
                                               self.principal, self.session_token))
                 and _PROJECT.fullmatch(self.project)
                 and re.fullmatch(r"[A-Za-z0-9]{32}", self.deployment_id)
                 and re.fullmatch(r"robot:pam-[a-z0-9-]{0,58}[a-z0-9]", self.principal)
                 and re.fullmatch(r"[a-f0-9]{32}", self.session_token),
                 "Invalid pilot robot credentials")

    @classmethod
    def from_file(cls, path):
        """Read a private JSON file containing exactly the four constructor fields."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                         and stat.S_IMODE(info.st_mode) in (0o400, 0o600)
                         and info.st_nlink == 1 and 0 < info.st_size <= 4096,
                         "Expected private robot credentials")
                raw = stream.read(4097)
                _require(len(raw) == info.st_size, "Incomplete robot credentials")
            return cls(**pach_auth._object(raw))
        except (OSError, ValueError, TypeError, RecursionError, pach_auth.Blocked):
            raise PachError("Cannot read pilot robot credentials") from None

    def _verify(self, cli):
        # Anonymous probes first. pachctl 2.12.2 does not reject an already
        # populated cluster_deployment_id when the server's value differs.
        try:
            pach_auth._read(cli, "auth", "whoami")
            cluster = pach_auth._object(pach_auth._read(cli, "inspect", "cluster", "--raw"))
            _require(cluster.get("deployment_id") == self.deployment_id
                     and cluster.get("paused", False) is False
                     and cluster.get("pending_restart", False) is False, "Unexpected pilot cluster")
            identity = pach_auth._read(cli, "auth", "whoami", token=self.session_token)
            match = re.fullmatch(r'You are "([^"\n]+)"\nsession expires: (.+)\n', identity)
            _require(match and match[1] == self.principal, "Unexpected pilot robot")
            expiry = datetime.strptime(match[2], "%d %b %y %H:%M UTC").replace(tzinfo=timezone.utc)
            _require(timedelta(0) < expiry - datetime.now(timezone.utc) <= timedelta(days=1),
                     "Expected a short-lived pilot robot session")
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError, pach_auth.Blocked):
            raise PachError("Robot authentication unavailable") from None


class LivePach:
    """One fresh project per revision. Only the host may select owners and targets."""

    def __init__(self, endpoint, *, project, image, timeout=180, pachctl="pachctl", node=None,
                 credentials=None):
        match = re.fullmatch(r"grpc://127\.0\.0\.1:([1-9][0-9]{0,4})", endpoint)
        _require(match and int(match[1]) <= 65535, "Expected an explicit loopback gRPC endpoint")
        _require(_PROJECT.fullmatch(project), "Expected a new pam- project")
        _require(node is None or re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", node),
                 "Invalid worker hostname")
        _require(type(timeout) in (float, int) and 0 < timeout <= 3600, "Invalid timeout")
        self.endpoint, self.project = endpoint, project
        self._credentials = credentials
        if credentials is None:
            self.pachctl = shutil.which(str(pachctl)) or str(pachctl)
        else:
            _require(type(credentials) is RobotCredentials and credentials.project == project
                     and endpoint == _PILOT and Path(pachctl).is_absolute(),
                     "Expected a scoped robot and explicit pilot pachctl")
            self.pachctl = str(pachctl)
        self.image, self.timeout = image, timeout
        self._pipeline = {"name": _PIPELINE, "project": {"name": project}}
        self._spec = {
            "pipeline": self._pipeline,
            "transform": self._transform(),
            "input": {"pfs": {"project": project, "repo": _TASKS, "repoType": "user",
                              "name": _TASKS, "branch": "master", "glob": _TASK}},
            "parallelismSpec": {"constant": "1"},
            "resourceRequests": {"cpu": 0.05, "disk": "128Mi", "memory": "128Mi"},
            "sidecarResourceRequests": {"cpu": 0.05, "disk": "128Mi", "memory": "128Mi"},
            "outputBranch": "master", "datumTries": "1", "reprocessSpec": "every_job",
        }
        if node:
            self._spec["schedulingSpec"] = {"nodeSelector": {"kubernetes.io/hostname": node}}
        self._lock = threading.RLock()
        self.before_upload = None  # Optional durable host-side receipt sink.
        self._spec_id = None
        self._blocked = set()
        self._evidence_repos = set()
        self._evidence_bytes = 0
        self._bindings = {}  # (repo, commit) -> (length, SHA-256), recorded before finish

    def _transform(self):
        image = self.image
        _require(re.fullmatch(r"(?:docker\.io/)?(?:library/)?busybox"
                              r"(?::[0-9][a-z0-9.\-]*|@sha256:[0-9a-f]{64})", image),
                 "Expected a BusyBox version or digest")
        return {"image": image, "cmd": ["/bin/sh", "-ec",
                                         "cp /pfs/tasks/task.json /pfs/out/task.json"]}

    def _job_transform(self):
        return self._spec["transform"]

    def _output(self, commit, binding):
        return _TASK, binding

    def _check_payload(self, data):
        if self._credentials is not None:
            _require(self._credentials.session_token.encode() not in data,
                     "Credential in transport payload")

    def _cmd(self, *args, data=b""):
        # No inherited context, credentials, proxies, transactions or metrics.
        context = {"pachd_address": self.endpoint}
        if self._credentials is not None:
            robot = self._credentials
            _require(self.endpoint == _PILOT and self.project == robot.project
                     and Path(self.pachctl).is_absolute(), "Robot scope changed")
            _require(all(not arg.startswith("--project") and robot.session_token not in arg
                         for arg in args), "Invalid scoped command")
            if args[1:2] == ("project",):
                _require(args in (("inspect", "project", robot.project, "--raw"),
                                  ("create", "project", robot.project)), "Robot project mismatch")
            self._check_payload(data)
            if args[0] != "version":
                # Never reuse a cached success after revocation, restart or rotation.
                self.probe()
                context.update(project=robot.project, session_token=robot.session_token,
                               cluster_deployment_id=robot.deployment_id)
        config = {"v2": {"active_context": "pam", "metrics": False,
                         "contexts": {"pam": context}}}
        cmd = [self.pachctl, "--no-color", *args]
        if args[0] != "version" and args[:2] not in (("create", "project"), ("inspect", "project")):
            cmd.extend(["--project", self.project])
        with tempfile.TemporaryDirectory(prefix="pam-pach-") as home:
            path = Path(home) / "config"
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
                stream.write(_encode(config))
            try:
                result = subprocess.run(cmd, input=data, capture_output=True, timeout=self.timeout,
                                        env={"HOME": home, "PACH_CONFIG": str(path)},
                                        cwd=home, check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                # Raw errors may contain task bytes, tokens or arbitrary server text.
                op = " ".join(args[:2])
                raise PachError(f"pachctl {op} failed ({type(exc).__name__})") from None
        self._check_payload(result.stdout)
        return result.stdout

    def probe(self) -> str:
        """Read both versions. pachctl version --raw emits two adjacent JSON objects."""
        try:
            raw = self._cmd("version", "--raw", "--timeout", "5s").decode().strip()
            client, end = json.JSONDecoder(object_pairs_hook=pach_auth._unique).raw_decode(raw)
            server = pach_auth._object(raw[end:])
        except (ValueError, RecursionError, pach_auth.Blocked):
            raise PachError("Invalid pachctl version response") from None
        for name, info in (("pachctl", _object(client)), ("pachd", server)):
            _require((info.get("major"), info.get("minor"), info.get("micro"),
                      info.get("additional", "")) == (2, 12, 2, ""), f"Expected {name} 2.12.2")
        if self._credentials is not None:
            self._credentials._verify(self.pachctl)
        return "2.12.2"

    def _ref(self, repo, commit, kind="user"):
        return {"id": commit, "repo": {"name": repo, "type": kind, "project": {"name": self.project}}}

    @staticmethod
    def _identity(ref):
        # In 2.12 the optional branch is client metadata. Repo includes project + type.
        return {"id": _object(ref).get("id"), "repo": ref.get("repo")}

    def _revision(self, *, allow_stopped=False):
        info = _json(self._cmd("inspect", "pipeline", _PIPELINE, "--raw"))
        spec = self._identity(info.get("spec_commit"))
        revision = _id(spec["id"])
        stopped = info.get("stopped", False)
        _require(info.get("version") == "1" and info.get("pipeline") == self._pipeline
                 and info.get("type") == "PIPELINE_TYPE_TRANSFORM"
                 and (stopped is False or (allow_stopped and stopped is True))
                 and spec == self._ref(_PIPELINE, revision, "spec"), "Unexpected pipeline identity")
        # Dry run and effective_spec_json use lowerCamelCase. inspect --raw uses proto field names.
        _require(_json(info.get("effective_spec_json", "")) == self._spec, "Pipeline defaults changed")
        return revision

    def provision(self, *, existing_project=False):
        """Create only. A scoped robot may use an explicitly prepared project."""
        with self._lock:
            _require(self._spec_id is None, "Already provisioned")
            _require(type(existing_project) is bool and (not existing_project or self._credentials),
                     "A prepared project requires robot credentials")
            self.probe()
            if existing_project:
                info = _json(self._cmd("inspect", "project", self.project, "--raw"))
                grants = _object(info.get("auth_info"))
                _require(info.get("project") == {"name": self.project}
                         and grants.get("roles") in (["projectWriter"], ["projectOwner"])
                         and isinstance(grants.get("permissions"), list)
                         and "PROJECT_CREATE_REPO" in grants["permissions"],
                         "Expected a scoped project writer or owner")
            else:
                self._cmd("create", "project", self.project)
            self._cmd("create", "repo", _TASKS)
            spec = _encode(self._spec)
            cmd = ("create", "pipeline", "--file", "-")
            dry = _json(self._cmd(*cmd, "--dry-run", "--raw", data=spec))
            _require(dry == self._spec, "Unexpected effective pipeline defaults")
            self._cmd(*cmd, data=spec)
            self._spec_id = self._revision()

    def _read(self, repo, commit, path, binding):
        """Verify the finished commit, exact one-file manifest, and bytes by ID."""
        target = f"{repo}@{commit}"
        info = _json(self._cmd("wait", "commit", target, "--raw"))
        ref = self._ref(repo, commit)
        _require(self._identity(info.get("commit")) == ref and info.get("finished")
                 and not info.get("error"), "Commit identity or finalization failed")
        item = _json(self._cmd("list", "file", f"{target}:/", "--raw"))
        file = _object(item.get("file"))
        _require(self._identity(file.get("commit")) == ref and file.get("path") == path
                 and item.get("file_type") == "FILE" and item.get("size_bytes") == str(binding[0]),
                 "Unexpected PFS file or size")
        raw = self._cmd("get", "file", f"{target}:{path}")
        _require((len(raw), _sha(raw)) == binding, "PFS content mismatch")
        return info, raw

    def _write(self, repo, path, content):
        _require(repo not in self._blocked, "Resolve prior ambiguous publication first")
        self._blocked.add(repo)
        binding = (len(content), _sha(content))
        marker = f"pam-{secrets.token_hex(16)}-sha256-{binding[1]}"
        try:
            raw = self._cmd("start", "commit", f"{repo}@master", "--message", marker)
            commit = _id(raw.decode("ascii", errors="replace").strip())
        except PachError:
            # Do not start a second commit. Only adopt our own fresh open commit.
            info = _json(self._cmd("inspect", "commit", f"{repo}@master", "--raw"))
            ref = self._identity(info.get("commit"))
            commit = _id(ref["id"])
            _require(info.get("description") == marker and ref == self._ref(repo, commit)
                     and not info.get("finishing") and not info.get("finished"),
                     "Unconfirmed commit start")
        target = f"{repo}@{commit}"
        if self.before_upload is not None:
            # A failed checkpoint leaves this commit open and the repo blocked.
            self.before_upload(self.project, self._spec_id, repo, commit, *binding)
        self._bindings[repo, commit] = binding
        try:
            # No --append. Never issue a second write after an uncertain response.
            try:
                self._cmd("put", "file", f"{target}:{path}", "--file", "-", data=content)
            except PachError:
                _require(self._cmd("get", "file", f"{target}:{path}") == content,
                         "Unconfirmed upload")
            try:
                self._cmd("finish", "commit", target)
            except PachError:
                info = _json(self._cmd("inspect", "commit", target, "--raw"))
                _require(info.get("finishing") or info.get("finished"), "Unconfirmed finish")
            self._read(repo, commit, path, binding)
        except PachError as exc:
            raise PachError(f"Unverified publication at {target} ({exc})") from None
        self._blocked.remove(repo)
        return commit

    def put_evidence(self, agent_id: str, content: bytes) -> dict:
        """The host must authorize the owner before calling this fixed-path transport."""
        repo = _evidence_repo(agent_id)
        _require(type(content) is bytes and 0 < len(content) <= _MAX_REPORT, "Invalid report size")
        try:
            report = content.decode()
        except UnicodeDecodeError:
            raise PachError("Expected a UTF-8 report") from None
        _require(report.strip() and all(c.isprintable() or c in "\t\n\r" for c in report),
                 "Expected nonempty text evidence")
        _check_text(report)
        self._check_payload(content)
        with self._lock:
            _require(self._spec_id, "Pilot not provisioned")
            _require(self._evidence_bytes + len(content) <= _MAX_EVIDENCE, "Evidence budget exhausted")
            if repo not in self._evidence_repos:
                self._cmd("create", "repo", repo)
                self._evidence_repos.add(repo)
            self._evidence_bytes += len(content)
            commit = self._write(repo, _REPORT, content)
            return {"repo": repo, "commit": commit, "path": _REPORT, "sha256": _sha(content)}

    def get_evidence(self, agent_id: str, commit: str) -> bytes:
        repo = _evidence_repo(agent_id)
        with self._lock:
            binding = self._bindings.get((repo, _id(commit)))
            _require(binding, "Unknown evidence handle")
            return self._read(repo, commit, _REPORT, binding)[1]

    def publish(self, packet: dict) -> str:
        raw = _encode(_object(packet))
        _require(len(raw) <= _MAX_PACKET, "Task too large")
        _check_text(raw.decode())
        self._check_payload(raw)
        with self._lock:
            _require(self._spec_id and self._revision() == self._spec_id, "Pipeline revision changed")
            return self._write(_TASKS, _TASK, raw)

    def wait(self, commit: str) -> dict:
        """Verify a specific job and its finished output, never the latest branch."""
        with self._lock:
            binding = self._bindings.get((_TASKS, _id(commit)))
            _require(binding and _TASKS not in self._blocked, "Unknown or unverified task")
            job = _json(self._cmd("wait", "job", f"{_PIPELINE}@{commit}", "--raw"))
            _require(job.get("job") == {"pipeline": self._pipeline, "id": commit}
                     and job.get("state") == "JOB_SUCCESS" and job.get("finished")
                     and job.get("pipeline_version") == "1"
                     and self._identity(job.get("output_commit")) == self._ref(_PIPELINE, commit),
                     "Job identity, version or completion failed")
            _require(job.get("data_total") == job.get("data_processed") == "1"
                     and all(job.get(key, "0") == "0"
                             for key in ("data_skipped", "data_failed", "data_recovered")),
                     "Expected one successful processed datum")
            details = _object(job.get("details"))
            expected = dict(self._spec["input"]["pfs"], commit=commit)
            expected["repo_type"] = expected.pop("repoType")
            _require(details.get("input") == {"pfs": expected}
                     and details.get("transform") == self._job_transform(),
                     "Job input or transform changed")
            path, expected_output = self._output(commit, binding)
            info, result = self._read(_PIPELINE, commit, path, expected_output)
            parents = info.get("direct_provenance")
            _require(isinstance(parents, list) and len(parents) == 2, "Missing direct provenance")
            refs = [self._identity(parent) for parent in parents]
            _require(self._ref(_TASKS, commit) in refs
                     and self._ref(_PIPELINE, self._spec_id, "spec") in refs,
                     "Unexpected task or specification provenance")
            return {"project": self.project, "repo": _TASKS, "commit": commit, "input_path": _TASK,
                    "pipeline": _PIPELINE, "pipeline_version": int(job["pipeline_version"]),
                    "image": details["transform"]["image"], "data_total": int(job["data_total"]),
                    "data_processed": int(job["data_processed"]),
                    "spec_commit": self._spec_id, "job": job["job"]["id"], "output_commit": commit,
                    "output_path": path, "sha256": _sha(result), "output": _json(result)}

    def run(self, packet: dict) -> dict:
        return self.wait(self.publish(packet))
