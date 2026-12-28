"""Non-waiting native reads for a Manager-owned pipeline or dispatch.

The Manager resolves the pin and step before calling this module. No upstream
specification, diagnostic, credential or arbitrary path enters the response.
"""
from hashlib import sha256
import re

from .chat_pps import PipelineError, _check, _ID, _identity, _json, _repo


_NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
_PIPELINES = {"PIPELINE_" + s for s in (
    "STATE_UNKNOWN", "STARTING", "RUNNING", "RESTARTING", "FAILURE", "PAUSED", "STANDBY", "CRASHING")}
_JOBS = {"JOB_" + s for s in (
    "STATE_UNKNOWN", "CREATED", "STARTING", "RUNNING", "FAILURE", "SUCCESS", "KILLED", "EGRESSING",
    "FINISHING", "UNRUNNABLE")}


def _pipeline(pps, pin, pipeline):
    name = pin["pipeline"]
    info = _json(pps._call("inspect", "pipeline", name, "--raw"))
    state = info.get("state", "PIPELINE_STATE_UNKNOWN")
    last = info.get("last_job_state", "JOB_STATE_UNKNOWN")
    stopped = info.get("stopped", False)
    _check(info["pipeline"] == pipeline and info["version"] == pin["version"]
           and info["type"] == "PIPELINE_TYPE_TRANSFORM"
           and _identity(info["spec_commit"], name, "spec", project=pps.project) == pin["spec_commit"]
           and state in _PIPELINES and last in _JOBS and type(stopped) is bool)
    return dict(state=state, stopped=stopped, last_job_state=last)


def _job(pps, pin, pipeline, commit):
    name = pin["pipeline"]
    info = _json(pps._call("inspect", "job", f"{name}@{commit}", "--raw"))
    state = info.get("state", "JOB_STATE_UNKNOWN")
    # A job may exist before any input has finished. Never infer a verified
    # result from its existence, state or datum counters.
    expected = dict(project=pps.project, repo=pin["repo"], repo_type="user",
                    name="p0", branch="master", glob="/turn.json", commit=commit)
    details = info.get("details", {})
    _check(info["job"] == dict(id=commit, pipeline=pipeline) and info["pipeline_version"] == pin["version"]
           and _identity(info["output_commit"], name, project=pps.project) == commit
           and type(details) is dict and ("input" not in details or details["input"] == {"pfs": expected})
           and state in _JOBS
           and type(info.get("finished", "")) is str)
    result = dict(job=commit, state=state, finished=bool(info.get("finished")), input_details_present="input" in details)
    for field in ("data_total", "data_processed", "data_skipped", "data_failed", "data_recovered"):
        value = info.get(field, "0")
        _check(re.fullmatch(r"0|[1-9][0-9]{0,18}", value) and int(value) < 2**63)
        result[field] = int(value)
    return result


def _commit(pps, pin, commit):
    name = pin["pipeline"]
    info = _json(pps._call("inspect", "commit", f"{name}@{commit}", "--raw"))
    _check(_identity(info["commit"], name, project=pps.project) == commit)
    parents = info["direct_provenance"]
    _check(type(parents) is list and len(parents) == 2
           and all(type(info.get(k, "")) is str for k in ("finishing", "finished", "error")))
    expected = [dict(repo=pin["repo"], type="user", commit=commit),
                dict(repo=name, type="spec", commit=pin["spec_commit"])]
    for item in expected:
        repo = _repo(item["repo"], item["type"], project=pps.project)
        _check(any(p["repo"] == repo and p["id"] == item["commit"] for p in parents))
    finished = bool(info.get("finished"))
    return dict(finishing=not finished and bool(info.get("finishing")), finished=finished,
                failed=bool(info.get("error")), direct_provenance=expected)


def _file(pps, pin, node, filename):
    _check(filename in ("agent.json", "output.txt", "digest.txt") and node["status"] == "completed"
           and node["verified"] is True and node["text"].strip()
           and re.fullmatch("[0-9a-f]{64}", node["output_sha256"]))
    # The saved digest covers agent.json. The two other artifacts are
    # deterministic functions of the verified text and the saved digest.
    output = node["text"].encode()
    manifest = (node["output_sha256"] + "  agent.json\n" + sha256(output).hexdigest() + "  output.txt\n").encode()
    raw = pps._call("get", "file", f'{pin["pipeline"]}@{node["commit"]}:/{filename}')
    _check(type(raw) is bytes and 0 < len(raw) <= 28 * 1024)
    checksum = sha256(raw).hexdigest()
    if filename == "agent.json":
        _check(checksum == node["output_sha256"] and _json(raw)["text"] == node["text"])
    else:
        _check(raw == (output if filename == "output.txt" else manifest))
    return dict(filename=filename, text=raw.decode(), size_bytes=len(raw), sha256=checksum)


def read(pps, action, pin, node=None, filename=None):
    """Resolve exactly one scoped native read, returning only allowlisted fields."""
    try:
        name = pin["pipeline"]
        repo = pin["repo"]
        generated = re.fullmatch(r"agent-[a-z][a-z0-9-]{0,23}-v[1-9][0-9]{0,8}", name) and repo == "in-" + name
        named = _NAME.fullmatch(name) and _NAME.fullmatch(repo) and name != repo
        _check((generated or named) and pin["version"] == "1" and _ID.fullmatch(pin["spec_commit"])
               and (action == "get_file" or filename is None))
        pipeline = dict(name=name, project=dict(name=pps.project))
        result = dict(project=pps.project, pipeline=name, version=pin["version"],
                      spec_commit=pin["spec_commit"], input_repo=pin["repo"])
        if action == "inspect_pipeline":
            _check(node is None)
            return dict(result, **_pipeline(pps, pin, pipeline))
        commit = node["commit"]
        _check(node["pin"] == pin and node["pipeline"] == name and _ID.fullmatch(commit))
        result["commit"] = commit
        if action == "inspect_job":
            return dict(result, **_job(pps, pin, pipeline, commit))
        if action == "inspect_commit":
            return dict(result, **_commit(pps, pin, commit))
        if action == "get_file":
            return dict(result, **_file(pps, pin, node, filename))
    except (PipelineError, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        pass
    raise PipelineError("Native read unavailable or inconsistent with the recorded agent revision and attempt.")
