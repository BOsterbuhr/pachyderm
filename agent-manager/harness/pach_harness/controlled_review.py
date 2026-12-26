"""Read one operator-pinned companion tree. The listener authenticates every observer."""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat

from .archive import _check_agents, _check_events, _public
from .host_adapter import VERSION
from .manager import canonical
from .models import parse_json
from .run_control import _APP, _ID, _LABEL, _PIN, _matches, _request_hash, _run, _summary


def _check(condition):
    if not condition:
        raise PermissionError("review_denied")


def _events(db, key, state, version):
    """Cross-check the committed history and receipts without invoking a tool."""
    events = []
    history = {actor: iter(calls) for actor, calls in state["history"].items()}
    agents = {a["id"]: a for a in state["agents"]}
    delegated, finished = {"a1"}, set()
    files, jobs = iter(state["artifacts"]), iter(state["jobs"])

    def check_file(owner, commit, path, content):
        file = next(files)
        _check((file["agent_id"], file["id"], file["path"]) == (owner, commit, path)
               and file["content"] == content and file["digest"] == sha256(content.encode()).hexdigest())

    rows = db.execute("""SELECT actor,seq,event,at,receipt,call_id,request_hash FROM step_calls
                         WHERE tenant=? AND project=? AND run_id=? AND seq IS NOT NULL ORDER BY seq""", key)
    for i, row in enumerate(rows, 1):
        event = parse_json(row["event"])
        actor = row["actor"]
        _check(row["seq"] == i and event["agent_id"] == actor)
        turn = next(history[actor])
        _check((event["tool"], event["detail"]) == (turn["tool"], turn["reason"]))
        request = dict(name=turn["tool"], arguments=dict(args=turn["args"], reason=turn["reason"]))
        _check(sha256(canonical([VERSION, i - 1, request]).encode()).hexdigest() == row["request_hash"])
        expected = dict(version=VERSION, checkpoint=i, call_id=row["call_id"], result=turn["result"])
        _check(row["receipt"] == canonical(expected))
        _check(actor in delegated and actor not in finished)
        args, result = turn["args"], turn["result"]
        if turn["tool"] == "spawn_agent":
            child = agents[result["id"]]
            _check(child["id"] == f"a{len(delegated) + 1}" and child["parent_id"] == actor
                   and (child["name"], child["task"]) == (args["name"], args["task"]))
            delegated.add(child["id"])
        elif turn["tool"] == "complete":
            finished.add(actor)
            _check(result["status"] == agents[actor]["status"] and result["status"] in ("completed", "incomplete"))
            if result["status"] == "completed":
                _check(agents[actor]["result"] == args["result"])
        elif turn["tool"] == "pfs_put":
            check_file(actor, result["commit"], "/" + args["path"], args["content"])
        elif turn["tool"] == "pps_run":
            job = next(jobs)
            _check(job == dict(id=result["job"], agent_id=actor, pipeline="review-notes",
                               input_commit=args["commit"], output_commit=result["output_commit"], status="success"))
            source, = (f for f in state["artifacts"] if f["id"] == job["input_commit"] and f["agent_id"] == actor)
            content = source["content"]
            report = (f'Input: {source["id"]}\nLines: {len(content.splitlines())}\n'
                      f'Words: {len(content.split())}\nSHA-256: {source["digest"]}\n')
            check_file(actor, job["output_commit"], f'/reviews/{job["id"]}.txt', report)
        events.append(dict(event, seq=i, at=row["at"]))
    _check(len(events) == version and delegated == agents.keys() == history.keys()
           and not list(files) and not list(jobs) and all(not list(calls) for calls in history.values()))
    for actor, node in agents.items():
        if actor not in finished:
            _check(node["status"] in ("queued", "running", "cancelled") and node["result"] == "")
    return events


class ControlledReview:
    """No schema initialization, credential access, native fallbacks or file bodies."""

    def __init__(self, control_db, tenant, project, run_id, revision):
        self.path = Path(control_db)
        _check(self.path.is_absolute() and _matches(tenant, _LABEL) and _matches(project, _LABEL)
               and _matches(run_id, _ID) and _matches(revision, _PIN))
        self.scope, self.run_id, self.revision = (tenant, project), run_id, revision
        self.identity = self.path.lstat()
        self.read()

    def _snapshot(self, db):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        _check(db.execute("PRAGMA application_id").fetchone()[0] == _APP
               and db.execute("PRAGMA user_version").fetchone()[0] == 2)
        row = _run(db, self.scope, self.run_id)
        _check(row["root"] == self.run_id and row["parent"] is None and row["revision"] == self.revision)
        key = *self.scope, self.run_id
        version, text = db.execute("""SELECT checkpoint,state FROM step_trees
                                      WHERE tenant=? AND project=? AND run_id=?""", key).fetchone()
        state = parse_json(text)
        summary = _summary(db, row)
        _check(state["mode"] == "simulation" and state["agents"][0]["task"] == state["goal"]
               and 0 <= version <= row["budget"] - summary["remaining"] <= row["budget"]
               and row["request_hash"] == _request_hash(state["goal"], self.revision, row["budget"]))
        events = _events(db, key, state, version)
        # Keep private history, request IDs, actor pins, receipts and all bodies
        # out of the projection, including the searchable text.
        for artifact in state["artifacts"]:
            artifact.pop("content", None)
        view = _public(dict(state, run_id=self.run_id, events=events))
        agents = _check_agents(view, [])
        _check_events(view, agents, [])
        _check((summary["state"] == "completed") == all(a["status"] == "completed" for a in agents.values()))
        return dict(view, version=version, tenant=self.scope[0], project=self.scope[1],
                    control_state=summary["state"])

    def read(self, *, after=0):
        try:
            parent = self.path.parent.lstat()
            info = self.path.lstat()
            _check(stat.S_ISDIR(parent.st_mode) and stat.S_ISREG(info.st_mode)
                   and parent.st_uid == info.st_uid == os.getuid() and info.st_nlink == 1
                   and not (parent.st_mode | info.st_mode) & 0o077
                   and os.path.samestat(info, self.identity))
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                view = self._snapshot(db)
            _check(type(after) is int and 0 <= after <= view["version"])
            view["events"] = view["events"][after:]
            return view
        except Exception:
            raise PermissionError("review_denied") from None
