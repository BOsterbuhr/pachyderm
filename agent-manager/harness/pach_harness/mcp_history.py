"""Private single-writer ledger and append-only-by-convention PFS audit projection."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
import sqlite3
import stat
import time
from uuid import uuid4

from .chat_adapter import encode
from .chat_pps import PipelineError, _check, _objects, _repo
from .studio_store import _open_private


def digest(value):
    return sha256(encode(value)).hexdigest()


@contextmanager
def history(directory, deployment):
    """One process per workspace. All method calls are serialized by the host."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise PermissionError
    lock = _open_private(directory / "server.lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / "history.sqlite3"
        os.close(_open_private(path))
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, check_same_thread=False)
        try:
            yield History(db, deployment)
        finally:
            db.close()
    finally:
        os.close(lock)


class History:
    def __init__(self, db, deployment):
        self.db = db
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA trusted_schema=OFF;
            CREATE TABLE IF NOT EXISTS binding(deployment TEXT, identity TEXT);
            CREATE TABLE IF NOT EXISTS runs(
                conversation TEXT, request TEXT, tid TEXT UNIQUE, state TEXT, data TEXT,
                PRIMARY KEY(conversation, request));
            CREATE INDEX IF NOT EXISTS recent ON runs(conversation);
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY, conversation TEXT, body TEXT, sent INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS timeline ON events(conversation, seq);
            CREATE INDEX IF NOT EXISTS pending ON events(sent, seq);
        """)
        with db:
            if not db.execute("SELECT 1 FROM binding").fetchone():
                db.execute("INSERT INTO binding VALUES(?,?)", (deployment, uuid4().hex))
            binding = db.execute("SELECT * FROM binding").fetchone()
            if binding["deployment"] != deployment:
                raise PermissionError
            self.identity = binding["identity"]
            self.repo = "mcp-audit-" + self.identity[:20]
            for row in db.execute("SELECT data FROM runs WHERE state IN ('queued','running')").fetchall():
                run = json.loads(row["data"])
                self.finish(run, "interrupted", "Execution was interrupted. Inspect the original jobs and attempts.")

    def get(self, conversation, request=None):
        if request is None:
            row = self.db.execute("SELECT data FROM runs WHERE conversation=? ORDER BY rowid DESC LIMIT 1",
                                  (conversation,)).fetchone()
        else:
            row = self.db.execute("SELECT data FROM runs WHERE conversation=? AND request=?",
                                  (conversation, request)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, run):
        self.db.execute("""INSERT INTO runs VALUES(?,?,?,?,?)
            ON CONFLICT(conversation,request) DO UPDATE SET state=excluded.state,data=excluded.data
            WHERE runs.tid=excluded.tid""", (run["conversation"], run["request_id"], run["turn_id"],
                                             run["status"], json.dumps(run, ensure_ascii=False)))

    def event(self, conversation, kind, **data):
        previous = self.db.execute("SELECT seq FROM events WHERE conversation IS ? ORDER BY seq DESC LIMIT 1",
                                   (conversation,)).fetchone()
        seq = self.db.execute("INSERT INTO events(conversation) VALUES(?)", (conversation,)).lastrowid
        event = dict(id=f"event:{seq}", conversation=conversation, kind=kind, at=time.time(),
                     parents=[f"event:{previous[0]}"] if previous else [], **data)
        self.update(event)
        return event

    def update(self, event):
        self.db.execute("UPDATE events SET body=?,sent=0 WHERE seq=?",
                        (json.dumps(event), int(event["id"].split(":")[1])))

    def finish(self, run, state, error=None):
        run.update(status=state, finished_at=time.time())
        if error:
            run["error"] = error
        for node in run["nodes"].values():
            if node["status"] in ("waiting", "executing", "verifying"):
                node["status"] = "unknown" if node["status"] != "waiting" else "skipped"
        self.save(run)
        event = self.event(run["conversation"], "result", turn_id=run["turn_id"], status=state,
                           request_id=run["request_id"], commit=run.get("commit"), error=error,
                           nodes=[{k: v for k, v in node.items() if k != "text"} for node in run["nodes"].values()])
        event["parents"].extend(run["nodes"][key]["id"] for key in leaves(run))
        self.update(event)

    def page(self, conversation, before=2**53):
        rows = self.db.execute("""SELECT seq,body FROM events WHERE conversation=? AND seq<?
                               ORDER BY seq DESC LIMIT 11""", (conversation, before)).fetchall()
        return dict(events=[json.loads(r["body"]) for r in reversed(rows[:10])],
                    before=rows[9]["seq"] if len(rows) > 10 else None)

    def pending(self):
        row = self.db.execute("SELECT seq,body FROM events WHERE sent=0 ORDER BY seq LIMIT 1").fetchone()
        if row:
            return row["seq"], encode(json.loads(row["body"]))

    def mirror(self, pipeline, seq, data):
        """A separate repo keeps status reads from triggering more agent jobs."""
        description = "Pachyderm MCP audit " + self.identity
        for item in _objects(pipeline._call("list", "repo", "--raw")):
            ref = item.get("repo")
            _check(type(ref) is dict)
            if ref.get("name") == self.repo:
                grants = item.get("auth_info")
                _check(ref == _repo(self.repo) and item.get("description") == description
                       and type(grants) is dict and type(grants.get("roles")) is list
                       and "repoOwner" in grants["roles"])
                break
        else:
            pipeline._call("create", "repo", self.repo, "--description", description)
        path = f"{self.repo}@master:/events/{seq:012}.json"
        pipeline._call("put", "file", path, "--file", "-", data=data)
        if pipeline._call("get", "file", path) != data:
            raise PipelineError("MCP event readback failed.")


def leaves(run):
    parents = {p for key in run["active"] for p in run["graph"][key]["needs"]}
    return [k for k in run["active"] if k not in parents]
