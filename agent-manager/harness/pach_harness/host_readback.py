"""Verify a completed host-step case against the stopped native pilot."""
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
from types import SimpleNamespace
from uuid import UUID

from . import archive, host_step, native_dispatch, native_pilot, pach_auth
from .live_pach import RobotCredentials, _PILOT, _encode, _id, _require, _sha
from .pilot import IMAGE, TRANSFORM
from .reconcile import Observer
from .store import _APP_ID
from .tree import _read, _visible


def _private_file(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
             and not info.st_mode & 0o077 and 0 < info.st_size <= 8 << 20, "Unsafe host file")


@contextmanager
def _database(path, version, app):
    # Store and Journal constructors can initialize or migrate files. Only read closed databases.
    _private_file(path)
    _require(not list(path.parent.glob(path.name + "-*")), "Unsettled database")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA user_version").fetchone() == (version,)
                 and db.execute("PRAGMA application_id").fetchone() == (app,), "Wrong database")
        yield db


def _checkpoint(directory, case):
    snapshot = native_pilot._private(directory / "snapshot.json", limit=1 << 20)
    with _database(directory / "tree.db", 2, _APP_ID) as db:
        row, = db.execute("SELECT run_id, request_key, spec, version, state, turn_limit FROM runs")
        run, project, spec, version, raw, budget = row
        state = pach_auth._object(raw)
        profile = dict(host_step=1, project=project, image=IMAGE, transform=TRANSFORM)
        _require(run == case["run_id"] and project == case["project"]
                 and 0 < version <= budget == 32 and not db.execute("SELECT 1 FROM tree_leases").fetchone()
                 and _encode(pach_auth._object(spec)) == _encode(dict(tree_v1=state["goal"], profile=profile))
                 and f', {case["free_m"]}m free.' in state["goal"], "Wrong host checkpoint")
        events = []
        for owner, seq, at, payload in db.execute("SELECT run_id, seq, at, payload FROM events ORDER BY seq"):
            _require(owner == run and seq == len(events) + 1, "Foreign or missing turn")
            events.append(dict(pach_auth._object(payload), seq=seq, at=at))
    expected = dict(run_id=run, events=events, **{k: state[k] for k in (
        "mode", "project", "agents", "goal", "artifacts", "jobs", "sandbox_receipts")})
    _require(state["mode"] == "live-pilot" and state["project"] == project
             and len(events) == version and _encode(snapshot) == _encode(expected)
             and not archive._review(archive._public(snapshot))["gaps"], "Incomplete host case")
    return snapshot, state


def _journal(directory, case, expected, receipts):
    path = directory / "calls.json"
    _private_file(path)
    exported = archive._json(archive._read(path, 1 << 20))
    with _database(directory / "calls.db", 1, 0) as db:
        db.row_factory = sqlite3.Row
        records = [dict(row) for row in db.execute("""SELECT seq, at, call_id, actor, tool,
            args_sha256, delivery_id, status FROM call_events
            WHERE tenant='pilot' AND run_id=? ORDER BY seq""", (case["run_id"],))]
        _require(db.execute("SELECT count(*) FROM call_events").fetchone()[0] == len(records)
                 and len(records) == 2 * len(expected)
                 and archive._encode(records) == archive._encode(exported), "Incomplete host journal")
        for call, raw in db.execute("""SELECT call_id, receipt FROM call_events
                                      WHERE status='completed' AND tool!='sandbox'"""):
            _require(_encode(pach_auth._object(raw)) == _encode(receipts.pop(call)),
                     "Changed native receipt")
        _require(not receipts, "Missing native receipt")
        guests = {call: pach_auth._object(raw) for call, raw in db.execute(
            "SELECT call_id, receipt FROM call_events WHERE status='completed' AND tool='sandbox'")}
    deliveries = set()
    for i, (call, actor, tool, digest) in enumerate(expected):
        start, end = records[2 * i:2 * i + 2]
        delivery = _id(start["delivery_id"])
        _require(delivery not in deliveries and start["status"] == "intent"
                 and (start["call_id"], start["actor"], start["tool"]) == (call, actor, tool)
                 and (digest is None or start["args_sha256"] == digest)
                 and end == dict(start, seq=start["seq"] + 1, status="completed", at=end["at"]),
                 "Unresolved or inconsistent call")
        deliveries.add(delivery)
    return guests, {row["call_id"]: row["args_sha256"] for row in records if row["tool"] == "sandbox"}


def _inventory(directory, case, snapshot, state):
    """Bind every PFS/PPS turn to an authorized, already visible handle in this run."""
    run = case["run_id"]
    init = dict(case)
    del init["spec"]
    calls = [("init", "host", "provision", _sha(_encode(init)))]
    receipts = {"init": dict(project=case["project"], spec=case["spec"])}
    agents = {a["id"]: a for a in snapshot["agents"]}
    turns = {actor: iter(rows) for actor, rows in state["history"].items()}
    reports, files, jobs, bindings = {}, [], [], {}
    for event, vm in zip(snapshot["events"], snapshot["sandbox_receipts"], strict=True):
        seq, actor, tool = event["seq"], event["agent_id"], event["tool"]
        step = _sha(_encode(dict(schema=1, run=run, actor=actor, turn=seq)))[:32]
        call = next(turns[actor], None)
        _require(call and call["tool"] == tool and call["reason"] == event["detail"]
                 and vm["step_id"] == step and vm["image"] == IMAGE, "Wrong turn")
        calls.append((f"{seq}/sandbox", actor, "sandbox", None))
        args, result = call["args"], call["result"]
        if tool in ("pps_inspect", "pfs_get"):
            rows, key = (jobs, "job") if tool == "pps_inspect" else (files, "commit")
            target = _read(rows, args[key], _visible(snapshot, agents[actor]))
            _require(_encode(result) == _encode(target), "Wrong read handle")
        if tool not in ("pfs_put", "pps_run"):
            continue
        item = snapshot["artifacts"][len(files)]
        commit = item["commit"]
        _require(actor in host_step._WRITERS and actor == item["agent_id"], "Unauthorized writer")
        if tool == "pfs_put":
            repo = "evidence-" + actor
            _require(actor not in reports and item["repo"] == repo
                     and args == dict(path="/report.md", content=item["content"])
                     and result == dict(path="/report.md", repo=repo, commit=commit, sha256=item["digest"]),
                     "Unexpected report")
            reports[actor] = item
            calls.append((f"{seq}/pfs_put", actor, "pfs_put", _sha(_encode(args))))
            receipts[f"{seq}/pfs_put"] = result
        else:
            repo = "tasks"
            source = reports[actor]["commit"]
            job = snapshot["jobs"][len(jobs)]
            packet = pach_auth._object(item["content"])
            _require(not any(j["agent_id"] == actor for j in jobs)
                     and args == dict(pipeline="review-notes", commit=source)
                     and result == dict(job=commit, output_commit=commit, status="success")
                     and job["id"] == commit and job["agent_id"] == actor
                     and job["source_commit"] == source and job["spec_commit"] == case["spec"]
                     and job["image"] == TRANSFORM and item["repo"] == "review-notes"
                     and packet["turn"] == seq, "Unexpected review job")
            jobs.append(job)
            calls.append((f"{seq}/publish", actor, "publish", item["digest"]))
            calls.append((f"{seq}/wait", actor, "wait", _sha(_encode(dict(commit=commit)))))
            receipts[f"{seq}/publish"] = dict(commit=commit)
            receipts[f"{seq}/wait"] = dict(
                project=case["project"], repo=repo, commit=commit, input_path="/task.json",
                pipeline="review-notes", pipeline_version=1, image=TRANSFORM, data_total=1,
                data_processed=1, spec_commit=case["spec"], job=commit, output_commit=commit,
                output_path="/task.json", sha256=job["sha256"], output=packet)
        files.append(item)
        row = dict(run_id=run, turn=seq, actor=actor, project=case["project"], spec=case["spec"],
                   repo=repo, commit=commit, size=len(item["content"].encode()), sha256=item["digest"])
        bindings[f"binding-{seq:03d}.json"] = row

    _require(len(reports) == len(jobs) > 0 and files == snapshot["artifacts"] and jobs == snapshot["jobs"]
             and turns.keys() == agents.keys() and all(next(rows, None) is None for rows in turns.values())
             and {p.name for p in directory.glob("binding-*.json")} == bindings.keys(),
             "Incomplete host coverage")
    for name, expected in bindings.items():
        _require(_encode(native_pilot._private(directory / name)) == _encode(expected), "Wrong binding")
    guests, digests = _journal(directory, case, calls, receipts)
    tree = host_step.HostTree(None, run)
    tree.goal, tree.free_m = snapshot["goal"], case["free_m"]
    tree.pach = SimpleNamespace(_spec_id=case["spec"])
    proposals = host_step._replay_steps(tree, snapshot, digests, guests, len(guests), state)
    return bindings.values(), proposals


def _utc_order(value):
    """Validate the UTC calendar and compare all nine possible protobuf fractional digits."""
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                         r"(?:\.([0-9]{1,9}))?(?:Z|\+00:00)", value) if type(value) is str else None
    _require(match, "Expected a UTC job timestamp")
    return datetime.fromisoformat(match[1]), (match[2] or "").ljust(9, "0")


class _StoppedObserver(Observer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job_times = []

    def _cmd(self, *args, data=b""):
        raw = super()._cmd(*args, data=data)
        if args[:2] == ("inspect", "pipeline"):
            # Apply the stronger terminal-case requirement to the same response as _revision.
            info = pach_auth._object(raw)
            _require(info.get("stopped") is True and info.get("state") == "PIPELINE_PAUSED",
                     "Pipeline stop unconfirmed")
        elif args[:2] == ("wait", "job"):
            # LivePach.wait verifies the identity, outcome and provenance of this same response.
            info = pach_auth._object(raw)
            started, finished = info.get("started"), info.get("finished")
            _require(_utc_order(started) < _utc_order(finished), "Invalid job interval")
            self.job_times.append(dict(job=_id(info["job"]["id"]), job_started_utc=started,
                                       job_finished_utc=finished))
        return raw


@contextmanager
def validated_case(root, project):
    _require(native_dispatch._TREE.fullmatch(project), "Unexpected project")
    directory = root / project
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        _require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "Unsafe case")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        case = native_pilot._private(directory / "host.json")
        marker = native_pilot._private(directory / "native-tree.json")
        _require(_encode(marker) == _encode(dict(schema=1, project=project))
                 and _encode(case) == _encode(dict(marker, deployment=case["deployment"],
                     run_id=str(UUID(case["run_id"])), free_m=case["free_m"], spec=_id(case["spec"]),
                     validator=_sha(host_step._VALIDATOR.encode())))
                 and type(case["free_m"]) is int and case["free_m"] in (400, 600)
                 and re.fullmatch(r"[A-Za-z0-9]{32}", case["deployment"]), "Wrong case pins")
        snapshot, state = _checkpoint(directory, case)
        rows, proposals = _inventory(directory, case, snapshot, state)
        yield directory, case, rows, snapshot, proposals
    finally:
        os.close(fd)


def readback(root, project):
    with validated_case(root, project) as (directory, case, rows, snapshot, _):
        readers = {"review-notes"} | {r["repo"] for r in rows}
        with host_step._session(root, project, case["deployment"], "readback", readers) as robot:
            _require(type(robot) is RobotCredentials and robot.deployment_id == case["deployment"]
                     and robot.project == project, "Unexpected reader scope")
            reader = _StoppedObserver(_PILOT, project=project, image=TRANSFORM, node="desktop-worker",
                                      pachctl=root / "bin/pachctl", credentials=robot)
            observed = reader.reconcile(directory, include_bindings=True)
            _require(observed["project"] == project and observed["run_id"] == case["run_id"]
                     and observed["spec_commit"] == case["spec"]
                     and observed["verified_bindings"] == {
                         r["commit"]: (r["repo"], r["actor"], r["sha256"]) for r in rows}
                     and observed["verified_reports"] == [r["commit"] for r in rows if r["repo"] != "tasks"]
                     and observed["verified_jobs"] == [j["id"] for j in snapshot["jobs"]]
                     == [row["job"] for row in reader.job_times],
                     "Native readback mismatch")
    return dict(status="verified", project=project, reports=len(observed["verified_reports"]),
                jobs=len(observed["verified_jobs"]), spec_commit=case["spec"], pipeline_version=1,
                job_times=reader.job_times, stopped=True, matched=True, session_revoked=True,
                target_effect="unknown")


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        result = readback(args.runtime.resolve(strict=True), args.project)
    except (RuntimeError, OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, StopIteration,
            sqlite3.Error, subprocess.SubprocessError):
        print('{"status":"hold","reason":"host_or_native_readback_unverified"}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
