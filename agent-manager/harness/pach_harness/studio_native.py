"""Fixed, project-scoped PFS and PPS tools for the local Console worker.

StudioStore admits a single attempt before publish. Never retry a mutation
after losing a response. The run ID in the commit description is the lookup
key for operator reconciliation, even if the commit ID was never returned.
"""
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


_PROJECT = "pam-agents"
_OWNER = "user:reviewer@pam.local"
_REPORTS = "agent-reports"
_PIPELINE = "agent-review"
_REPORT = "/report.md"
_ID = re.compile(r"[0-9a-f]{32}")


class NativeError(RuntimeError):
    """Public errors never contain command output, credentials or file bytes."""


def _check(condition, error="Pachyderm returned unexpected metadata."):
    if not condition:
        raise NativeError(error)


def _ref(repo, commit, kind="user"):
    return dict(id=commit, repo=dict(name=repo, type=kind, project=dict(name=_PROJECT)))


def _identity(ref):
    _check(type(ref) is dict and type(ref.get("id")) is str and _ID.fullmatch(ref["id"]))
    return dict(id=ref["id"], repo=ref.get("repo"))


class StudioNative:
    def __init__(self, cli: Path, directory: Path):
        _check(cli.is_absolute() and directory.is_absolute(), "Invalid native configuration.")
        self._cli = cli
        self._config = directory / "config"
        try:
            self._spec = (directory / "spec").read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            raise NativeError("Missing native revision.") from None
        _check(_ID.fullmatch(self._spec), "Invalid native revision.")

    def _call(self, *args, data=b""):
        cmd = [str(self._cli), "--no-color", *args]
        if args[:3] != ("auth", "get", "project"):
            cmd.extend(["--project", _PROJECT])
        try:
            with TemporaryDirectory() as home:
                result = subprocess.run(cmd, cwd=home, input=data, capture_output=True, check=True,
                                        timeout=120 if args[:2] == ("wait", "job") else 20,
                                        env={"HOME": home, "PACH_CONFIG": str(self._config)})
        except (OSError, subprocess.SubprocessError):
            raise NativeError("Pachyderm operation unavailable. Check the project and access.") from None
        return result.stdout

    def _info(self, *args):
        try:
            obj = json.loads(self._call(*args, "--raw"))
        except (ValueError, RecursionError):
            raise NativeError("Malformed Pachyderm response.") from None
        _check(type(obj) is dict)
        return obj

    def _grant(self, owner, kind, name, role):
        if owner != _OWNER:
            return False
        try:
            lines = self._call("auth", "get", kind, name).decode().splitlines()
        except (NativeError, UnicodeError):
            return False
        return [line for line in lines if line.startswith(owner + ":")] == [f"{owner}: [{role}]"]

    def permitted(self, owner: str) -> bool:
        return self._grant(owner, "project", _PROJECT, "projectViewer")

    def repo_permitted(self, owner: str, repo: str) -> bool:
        role = {"agent-inputs": "repoWriter", _REPORTS: "repoReader", _PIPELINE: "repoReader"}.get(repo)
        return bool(role) and self._grant(owner, "repo", repo, role)

    def _finished(self, repo, commit):
        info = self._info("wait", "commit", f"{repo}@{commit}")
        _check(_identity(info.get("commit")) == _ref(repo, commit)
               and info.get("finished") and not info.get("error"))
        return info

    def read(self, repo, path, emit) -> str:
        _check(repo in ("agent-inputs", _REPORTS) and type(path) is str and len(path) <= 512
               and re.fullmatch(r"(?:/[a-zA-Z0-9_.-]+)+", path)
               and not {".", ".."}.intersection(path.split("/")), "Invalid PFS input.")
        # Resolve the branch just once. Reject an open head even if it has files.
        head = self._info("inspect", "commit", f"{repo}@master")
        ref = _identity(head.get("commit"))
        commit = ref["id"]
        _check(ref == _ref(repo, commit) and head.get("finished") and not head.get("error"),
               "The selected PFS input has no finished head.")
        target = f"{repo}@{commit}:{path}"
        info = self._info("inspect", "file", target)
        file = info.get("file")
        size = info.get("size_bytes")
        _check(type(file) is dict and _identity(file.get("commit")) == ref and file.get("path") == path
               and info.get("file_type") == "FILE" and type(size) is str and re.fullmatch(r"[0-9]{1,5}", size)
               and 0 < int(size) <= 32768, "Choose a nonempty UTF-8 file of at most 32 KiB.")
        raw = self._call("get", "file", target)
        _check(len(raw) == int(size) and b"\x00" not in raw, "Invalid PFS text file.")
        try:
            text = raw.decode()
        except UnicodeError:
            raise NativeError("The input file must be UTF-8.") from None
        emit("root", "pfs", "Read pinned PFS input.", dict(repo=repo, path=path, commit=commit))
        return text

    def _revision(self):
        info = self._info("inspect", "pipeline", _PIPELINE)
        _check(info.get("pipeline") == dict(name=_PIPELINE, project=dict(name=_PROJECT))
               and info.get("version") == "1" and not info.get("stopped")
               and _identity(info.get("spec_commit")) == _ref(_PIPELINE, self._spec, "spec"),
               "The registered pipeline is unavailable or has changed.")

    def publish(self, run_id: str, text: str, emit) -> None:
        _check(type(run_id) is str and _ID.fullmatch(run_id) and type(text) is str
               and text.strip() and len(text) <= 65536 and not re.search(r"[\x00\ud800-\udfff]", text),
               "Invalid report or run.")
        data = text.encode()
        self._revision()
        try:
            raw = self._call("start", "commit", f"{_REPORTS}@master", "--message", f"Agent run {run_id}")
            commit = raw.decode("ascii").strip()
            _check(_ID.fullmatch(commit))
            target = f"{_REPORTS}@{commit}"
            self._call("put", "file", target + ":" + _REPORT, "--file", "-", data=data)
            self._call("finish", "commit", target)
            self._finished(_REPORTS, commit)
            _check(self._call("get", "file", target + ":" + _REPORT) == data)
        except (NativeError, UnicodeError):
            raise NativeError(f"Publication unconfirmed. Inspect agent-reports for run {run_id} before retrying.") from None

        emit("root", "pfs", "Verified the published report.", dict(repo=_REPORTS, path=_REPORT, commit=commit))
        details = dict(pipeline=_PIPELINE, job=commit, commit=commit)
        emit("root", "pps", "Waiting for the report job.", dict(details, status="waiting"))
        try:
            self._verify_job(commit, data)
        except NativeError:
            emit("root", "pps", "Job or output could not be verified.", dict(details, status="unverified"))
            raise NativeError(f"Report published for run {run_id}. Check agent-review job {commit}.") from None
        emit("root", "pps", "Verified the report job and file digest.", dict(details, status="success"))

    def _verify_job(self, commit, data):
        job = self._info("wait", "job", f"{_PIPELINE}@{commit}")
        source = _ref(_REPORTS, commit)
        output = _ref(_PIPELINE, commit)
        expected = dict(project=_PROJECT, repo=_REPORTS, repo_type="user", name=_REPORTS,
                        branch="master", glob=_REPORT, commit=commit)
        details = job.get("details")
        _check(job.get("job") == dict(id=commit, pipeline=dict(name=_PIPELINE, project=dict(name=_PROJECT)))
               and job.get("state") == "JOB_SUCCESS" and job.get("finished") and job.get("pipeline_version") == "1"
               and job.get("data_processed") == job.get("data_total") == "1"
               and all(job.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered"))
               and _identity(job.get("output_commit")) == output and type(details) is dict
               and details.get("input") == {"pfs": expected})
        parents = self._finished(_PIPELINE, commit).get("direct_provenance")
        _check(type(parents) is list and len(parents) == 2)
        refs = [_identity(row) for row in parents]
        _check(source in refs and _ref(_PIPELINE, self._spec, "spec") in refs)
        digest = self._call("get", "file", f"{_PIPELINE}@{commit}:/digest.txt")
        _check(digest == (sha256(data).hexdigest() + "  report.md\n").encode())
