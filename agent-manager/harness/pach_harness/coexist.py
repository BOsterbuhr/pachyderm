"""Operator-run ordinary Pachyderm copy control. See ops/coexist.md before use."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import stat
import sys
import time

from . import native_dispatch, pach_auth
from .live_pach import LivePach, _PILOT, _encode, _id, _sha
from .native_setup import _objects
from .pilot import TRANSFORM

_PHASES = ("before", "during", "after")
_JOB_SECONDS = 180
_WINDOW_SECONDS = 720


class _Hold(Exception):
    """Fixed reason safe to print, never derived from remote output."""


def _check(ok, reason):
    if not ok:
        raise _Hold(reason)


def _save(directory, filename, record):
    fd = os.open(directory / filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(_encode(record))
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _trigger(stream, phase, deadline):
    # No unbounded readline on a partial line. Leave time to revoke the 15-minute robot.
    fd = stream.fileno()
    for expected in (phase + "\n").encode():
        remaining = deadline - time.monotonic()
        _check(remaining > 0 and select.select([fd], [], [], remaining)[0], "window_expired")
        byte = os.read(fd, 1)
        _check(byte, "input_closed")
        _check(byte[0] == expected, "unexpected_input")


def _grants(client, robot):
    # Direct project and user-repo bindings. No cluster admin token in this check.
    project, writer = client.project, robot.principal
    pipeline = f"pipeline:{project}/review-notes"
    expected = {
        ("project", project): [f"{writer}: [projectWriter]", "pach:root: [projectOwner]"],
        ("repo", "tasks"): [f"{writer}: [repoOwner]", f"{pipeline}: [repoReader]"],
        ("repo", "review-notes"): [f"{writer}: [repoOwner]", f"{pipeline}: [repoWriter]"],
    }
    snapshot = {}
    for (kind, name), grants in expected.items():
        client.probe()
        flags = ("--project", project) if kind == "repo" else ()
        raw = pach_auth._read(client.pachctl, "auth", "get", kind, name, *flags,
                              token=robot.session_token)
        lines = sorted(raw.splitlines())
        _check(lines == sorted(grants), "unexpected_" + name.split("-")[0] + "_bindings"
               if kind == "repo" else "unexpected_project_bindings")
        snapshot[name] = lines
    return _sha(_encode(snapshot))


def _utc(value):
    stamp = datetime.fromisoformat(value)
    _check(stamp.tzinfo is not None, "invalid_timestamp")
    return stamp.astimezone(timezone.utc)


def _jobs(client, spec, commits):
    # PPS can create one zero-datum job at the spec commit when the pipeline is created.
    raw = client._cmd("list", "job", "--expand", "--history", "all", "--raw")
    rows = {}
    for info in _objects(raw.decode()):
        job = info["job"]
        cid = _id(job["id"])
        _check(cid not in rows and job["pipeline"] == client._pipeline
               and info["pipeline_version"] == "1" and info["state"] == "JOB_SUCCESS",
               "unexpected_job")
        count = "0" if cid == spec else "1"
        _check(info.get("data_total", "0") == info.get("data_processed", "0") == count
               and all(info.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered")),
               "unexpected_datums")
        start, end = _utc(info["started"]), _utc(info["finished"])
        _check(_utc(info["created"]) <= start <= end, "invalid_job_order")
        rows[cid] = (start.isoformat(), end.isoformat())
    _check(set(rows) - {spec} == commits, "job_inventory_changed")
    return rows


def _phase(client, robot, phase, directory, receipts, spec, grants, deadline):
    _check(_grants(client, robot) == grants, "grants_changed")
    packet = dict(schema=1, project=client.project, phase=phase)
    raw = _encode(packet)
    digest = _sha(raw)
    recorded = []

    def checkpoint(project, revision, repo, commit, size, sha256):
        _check((project, revision, repo, size, sha256) == (client.project, spec, "tasks", len(raw), digest),
               "input_mismatch")
        _save(directory, phase + "-input.json", dict(project=project, repo=repo, commit=_id(commit),
              spec_commit=spec, size=size, sha256=sha256, path="/task.json"))
        recorded.append(commit)

    client.before_upload = checkpoint
    started = datetime.now(timezone.utc).isoformat()
    tick = time.monotonic()
    _check(tick < deadline, "window_expired")
    # LivePach verifies the exact task and output manifests, both direct provenance commits,
    # transform, version and one successful datum. No dispatch or agent call here.
    receipt = client.run(packet)
    done = time.monotonic()
    _check(done - tick <= _JOB_SECONDS and done < deadline, "deadline_missed")
    cid = _id(receipt["commit"])
    commits = {row["job"] for row in receipts}
    _check(recorded == [cid] and cid != spec and cid not in commits and receipt["output"] == packet
           and receipt["sha256"] == digest and receipt["job"] == receipt["output_commit"] == cid
           and receipt["pipeline_version"] == 1 and receipt["spec_commit"] == spec
           and receipt["image"] == TRANSFORM and receipt["project"] == client.project
           and receipt["pipeline"] == "review-notes", "receipt_mismatch")
    jobs = _jobs(client, spec, commits | {cid})
    _check(client._revision() == spec and _grants(client, robot) == grants, "control_changed")
    _check(time.monotonic() < deadline, "window_expired")
    return dict(phase=phase, project=client.project, pipeline="review-notes", pipeline_version=1,
                spec_commit=spec, image=TRANSFORM, job=cid, input_commit=cid, output_commit=cid,
                sha256=digest, grants_sha256=grants, data_total=1, data_processed=1,
                submitted_utc=started, job_started_utc=jobs[cid][0], job_finished_utc=jobs[cid][1],
                elapsed_ms=round((done - tick) * 1000), deadline_seconds=_JOB_SECONDS,
                empty_bootstrap=spec in jobs)


def run(root, project, stream):
    _check(native_dispatch._TREE.fullmatch(project), "invalid_project")
    meta = root.lstat()
    _check(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o700,
           "unsafe_runtime")
    directory = root / project
    directory.mkdir(mode=0o700)
    _save(directory, "native-tree.json", dict(project=project, schema=1))
    deadline = time.monotonic() + _WINDOW_SECONDS
    receipts, reason = [], None
    with native_dispatch.session(root, project, provision=True, reports=True) as robot:
        # Exit the session normally on EOF or an invalid receipt so its post-yield
        # token revocation check still runs. Never replay an ambiguous publication.
        try:
            client = LivePach(_PILOT, project=project, image=TRANSFORM, timeout=_JOB_SECONDS,
                              node="desktop-worker", pachctl=root / "bin/pachctl", credentials=robot)
            client.provision(existing_project=True)
            spec = _id(client._spec_id)
            grants = _grants(client, robot)
            for phase in _PHASES:
                if phase != "before":
                    _trigger(stream, phase, deadline)
                row = _phase(client, robot, phase, directory, receipts, spec, grants, deadline)
                receipts.append(row)
                print(json.dumps(row), flush=True)
        except _Hold as exc:
            reason = str(exc)
        except (Exception, KeyboardInterrupt):
            reason = "control_interrupted"
    result = dict(status="incomplete" if reason else "samples_verified", project=project,
                  receipts=receipts, session_revoked=True, independent_owner=False,
                  overlap_verified=False, decision="HOLD")
    if reason:
        result["reason"] = reason
    _save(directory, "coexist.json", result)
    return result


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native", action="store_true", required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        result = run(args.runtime.absolute(), args.project, sys.stdin)
    except (Exception, KeyboardInterrupt):
        result = dict(status="unverified", decision="HOLD", reason="inspect_project_and_cleanup")
    print(json.dumps(result), flush=True)
    return int(result["status"] != "samples_verified")


if __name__ == "__main__":
    raise SystemExit(main())
