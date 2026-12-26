"""Trusted local driver for one fixed native transform per conversation.

The PFS file is data only. Neither the model nor the sandbox controls a command,
image, resource name, endpoint or Pachyderm credential. Chat is a single writer.
"""
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .models import parse_json


_PROJECT = "pam-chat"
_ID = re.compile(r"[0-9a-f]{32}")
_PATH = "/turn.json"
_IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
_COMMAND = ("cd /pfs/turns && cat turn.json > /pfs/out/turn.json && "
            "sha256sum turn.json > /pfs/out/digest.txt && wc -l -w -c turn.json > /pfs/out/statistics.txt")


class PipelineError(RuntimeError):
    """Safe to show in a conversation. Never include upstream diagnostics."""


def _check(value, message="Pachyderm returned unexpected conversation metadata."):
    if not value:
        raise PipelineError(message)


def _spec(cid):
    resources = dict(cpu=0.05, memory="128Mi", disk="128Mi")
    return dict(
        pipeline=dict(name="run-" + cid[:16], project=dict(name=_PROJECT)),
        description="Harness conversation " + cid, autoscaling=True,
        transform=dict(image=_IMAGE, cmd=["/bin/sh", "-ec", _COMMAND]),
        input=dict(pfs=dict(project=_PROJECT, repo="in-" + cid[:16], repoType="user",
                            name="turns", branch="master", glob=_PATH)),
        parallelismSpec=dict(constant="1"), outputBranch="master", datumTries="1", reprocessSpec="every_job",
        schedulingSpec=dict(nodeSelector={"kubernetes.io/hostname": "desktop-worker"}),
        resourceRequests=resources, sidecarResourceRequests=resources.copy())


def _repo(name, kind="user"):
    return dict(name=name, type=kind, project=dict(name=_PROJECT))


def _identity(ref, repo, kind="user"):
    _check(type(ref) is dict and ref.get("repo") == _repo(repo, kind)
           and type(ref.get("id")) is str and _ID.fullmatch(ref["id"]))
    return ref["id"]


def _json(raw):
    try:
        result = parse_json(raw.decode() if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError, RecursionError):
        raise PipelineError("Malformed conversation data or Pachyderm response.") from None
    _check(type(result) is dict)
    return result


def _objects(raw):
    """pachctl list --raw emits adjacent JSON objects, including zero for an empty list."""
    decoder = json.JSONDecoder()
    try:
        text = raw.decode()
        i = 0
        while i < len(text):
            if text[i].isspace():
                i += 1
                continue
            _, end = decoder.raw_decode(text, i)
            yield _json(text[i:end])
            i = end
    except (ValueError, RecursionError):
        raise PipelineError("Invalid Pachyderm inventory.") from None


class ChatPPS:
    def __init__(self, cli: Path, config: Path):
        self._cli, self._config = Path(cli), Path(config)
        _check(self._cli.is_absolute() and self._config.is_absolute(), "Check the chat publisher configuration.")

    def _call(self, *args, data=b""):
        cmd = [str(self._cli), "--no-color", *args, "--project", _PROJECT]
        try:
            with TemporaryDirectory() as home:
                return subprocess.run(cmd, input=data, cwd=home, capture_output=True, check=True,
                                      timeout=120 if args[:2] == ("wait", "job") else 20,
                                      env={"HOME": home, "PACH_CONFIG": str(self._config)}).stdout
        except (OSError, subprocess.SubprocessError):
            raise PipelineError("Pachyderm operation unavailable. Check the chat publisher and project.") from None

    def _revision(self, spec):
        name = spec["pipeline"]["name"]
        info = _json(self._call("inspect", "pipeline", name, "--raw"))
        _check(info.get("pipeline") == spec["pipeline"] and info.get("version") == "1"
               and info.get("type") == "PIPELINE_TYPE_TRANSFORM" and not info.get("stopped")
               and _json(info.get("effective_spec_json")) == spec,
               "Conversation pipeline is stopped or its definition has changed.")
        return _identity(info.get("spec_commit"), name, "spec")

    def _prepare(self, spec):
        repo, pipeline = spec["input"]["pfs"]["repo"], spec["pipeline"]["name"]
        existing = set()
        for row in _objects(self._call("list", "repo", "--raw")):
            ref = row.get("repo")
            _check(type(ref) is dict)
            name = ref.get("name")
            if name in (repo, pipeline):
                grants = row.get("auth_info") or {}
                _check(ref == _repo(name) and name not in existing and type(grants) is dict
                       and type(grants.get("roles")) is list and "repoOwner" in grants["roles"]
                       and (name != repo or row.get("description") == spec["description"]),
                       "Conversation repository ownership or identity changed.")
                existing.add(name)
        _check(not existing or existing == {repo, pipeline},
               "Incomplete conversation setup. Inspect the conversation repositories.")
        if not existing:
            self._call("create", "repo", repo, "--description", spec["description"])
            data = json.dumps(spec).encode()
            create = ("create", "pipeline", "--file", "-")
            _check(_json(self._call(*create, "--dry-run", "--raw", data=data)) == spec,
                   "Unexpected conversation pipeline defaults.")
            self._call(*create, data=data)
        return self._revision(spec)

    def _existing(self, repo, tid, revision):
        # Pin prior input commits to the same revision. Never write again after an
        # ambiguous start/upload. A repeated delivery may only verify its old bytes.
        found = None
        for row in _objects(self._call("list", "commit", repo, "--origin", "user", "--raw")):
            commit = _identity(row.get("commit"), repo)
            description = row.get("description", "")
            _check(row.get("finished") and not row.get("error") and type(description) is str
                   and re.fullmatch(r"Harness turn [0-9a-f]{32} " + revision, description),
                   "Unexpected or unfinished input. Inspect the original conversation commit.")
            if description == f"Harness turn {tid} {revision}":
                _check(found is None, "Multiple commits for the same turn. Inspect the original job.")
                found = commit
        return found

    def _finished(self, repo, commit):
        info = _json(self._call("wait", "commit", f"{repo}@{commit}", "--raw"))
        _check(_identity(info.get("commit"), repo) == commit and info.get("finished") and not info.get("error"))
        return info

    def _verify(self, spec, revision, commit, payload):
        repo, name = spec["input"]["pfs"]["repo"], spec["pipeline"]["name"]
        self._finished(repo, commit)
        _check(self._call("get", "file", f"{repo}@{commit}:{_PATH}") == payload)
        job = _json(self._call("wait", "job", f"{name}@{commit}", "--raw"))
        expected = dict(project=_PROJECT, repo=repo, repo_type="user", name="turns",
                        branch="master", glob=_PATH, commit=commit)
        details = job.get("details")
        _check(job.get("job") == dict(id=commit, pipeline=spec["pipeline"])
               and job.get("state") == "JOB_SUCCESS" and job.get("finished") and job.get("pipeline_version") == "1"
               and job.get("data_processed") == job.get("data_total") == "1"
               and all(job.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered"))
               and _identity(job.get("output_commit"), name) == commit and type(details) is dict
               and details.get("input") == {"pfs": expected})
        parents = self._finished(name, commit).get("direct_provenance")
        _check(type(parents) is list and len(parents) == 2 and all(type(row) is dict for row in parents))
        _check(any(p.get("repo") == _repo(repo) and p.get("id") == commit for p in parents)
               and any(p.get("repo") == _repo(name, "spec") and p.get("id") == revision for p in parents))
        _check(self._call("get", "file", f"{name}@{commit}:{_PATH}") == payload)
        digest = self._call("get", "file", f"{name}@{commit}:/digest.txt")
        _check(digest == (sha256(payload).hexdigest() + "  turn.json\n").encode()
               and self._revision(spec) == revision)

    def publish(self, cid: str, tid: str, payload: bytes, progress) -> dict:
        _check(all(type(v) is str and _ID.fullmatch(v) for v in (cid, tid))
               and type(payload) is bytes and 0 < len(payload) <= 1 << 20 and _json(payload),
               "Invalid conversation, turn or packet.")
        spec = _spec(cid)
        repo, name = spec["input"]["pfs"]["repo"], spec["pipeline"]["name"]
        info = dict(project=_PROJECT, repo=repo, pipeline=name, path=_PATH)
        progress("Checking the conversation pipeline.", dict(info))
        revision = self._prepare(spec)
        commit = self._existing(repo, tid, revision)
        if commit is None:
            progress("Publishing the turn to PFS.", dict(info))
            try:
                raw = self._call("start", "commit", repo + "@master", "--message", f"Harness turn {tid} {revision}")
                commit = raw.decode("ascii").strip()
                _check(_ID.fullmatch(commit))
                self._call("put", "file", f"{repo}@{commit}:{_PATH}", "--file", "-", data=payload)
                self._call("finish", "commit", f"{repo}@{commit}")
            except (PipelineError, UnicodeError):
                raise PipelineError(f"Publication unconfirmed. Inspect {repo} for turn {tid} before retrying.") from None
        info.update(commit=commit, job=commit)
        progress("Waiting for the native PPS job.", dict(info))
        try:
            self._verify(spec, revision, commit, payload)
        except PipelineError:
            raise PipelineError(f"Turn committed. Check {name} job {commit} and its output before retrying.") from None
        progress("Verified the job, output and digest.", dict(info))
        return info
