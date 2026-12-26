"""Single-writer Console run queue on a private local volume.

Only authenticated handlers supply owner. The runtime owns take, status, emit
and finish. Queued rows are the durable work list. A second process may not
recover this database while the first worker is alive.
"""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from uuid import uuid4

from .manager import canonical


_APP = 0x50414D53  # PAMS
_ID = r"[0-9a-f]{32}"
_ROUTE = re.compile(rf"/(agents|runs)/({_ID})/([a-z]+)")
_FIELDS = {"name", "description", "instructions", "objective", "model", "tools", "repo",
           "path", "max_tokens", "timeout_s", "sandbox", "approval", "interval_min"}
_TERMINAL = {"completed", "failed", "cancelled", "rejected"}
_PUBLIC = ("id", "agent_id", "revision", "status", "created_at", "started_at", "finished_at",
           "trigger", "output", "input_tokens", "output_tokens", "cost_usd", "error")

_SCHEMA = (
    """CREATE TABLE agents (
        owner TEXT NOT NULL, id TEXT PRIMARY KEY NOT NULL, revision INTEGER NOT NULL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL, next_at REAL,
        deleted INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE revisions (
        agent_id TEXT REFERENCES agents(id), revision INTEGER NOT NULL, definition TEXT NOT NULL,
        PRIMARY KEY(agent_id,revision))""",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY NOT NULL, agent_id TEXT NOT NULL, revision INTEGER NOT NULL,
        definition TEXT NOT NULL, trigger TEXT NOT NULL, status TEXT NOT NULL, resume_state TEXT,
        created_at REAL NOT NULL, started_at REAL, finished_at REAL, active_since REAL,
        elapsed_s REAL NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT 0,
        output TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL, FOREIGN KEY(agent_id,revision) REFERENCES revisions)""",
    """CREATE TABLE events (
        run_id TEXT REFERENCES runs(id), seq INTEGER NOT NULL, at REAL NOT NULL,
        actor TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY(run_id,seq))""",
    """CREATE TABLE requests (
        owner TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(owner,key))""",
    "CREATE INDEX queue ON runs(created_at) WHERE status='queued'",
    "CREATE INDEX pending ON runs(agent_id) WHERE finished_at IS NULL",
    "CREATE INDEX schedules ON agents(next_at) WHERE next_at IS NOT NULL",
    """CREATE TRIGGER fixed_run BEFORE UPDATE OF id,agent_id,revision,definition,trigger,created_at
        ON runs BEGIN SELECT RAISE(ABORT,'immutable run inputs'); END""",
    """CREATE TRIGGER fixed_revision BEFORE UPDATE ON revisions
        BEGIN SELECT RAISE(ABORT,'immutable revision'); END""",
)


class StudioError(ValueError):
    """Fixed messages only. Do not echo model inputs or native errors."""


def _require(ok, message="Invalid request."):
    if not ok:
        raise StudioError(message)


def _text(value, limit, *, blank=False):
    _require(type(value) is str and len(value) <= limit and (blank or value.strip())
             and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value),
             "Check text fields for missing, oversized or invalid values.")


def _validate(definition):
    d = definition
    _require(type(d) is dict and d.keys() == _FIELDS, "Missing or unexpected agent fields.")
    _text(d["name"], 64)
    _text(d["description"], 500, blank=True)
    _text(d["instructions"], 4000)
    _text(d["objective"], 4000)
    tools = d["tools"]
    _require(type(tools) is list and all(t in ("delegate", "read", "publish") for t in tools)
             and len(set(tools)) == len(tools), "Invalid tools.")
    _require(d["model"] in ("local", "astra", "demo"), "Unknown model.")
    _require(type(d["approval"]) is bool)
    _require(d["sandbox"] == "isolated" or d["sandbox"] == "restricted" and set(tools) <= {"delegate"},
             "Restricted agents cannot access repositories.")
    if "read" in tools:
        path = d["path"]
        _require(d["repo"] in ("agent-inputs", "agent-reports")
                 and type(path) is str and len(path) <= 512
                 and re.fullmatch(r"(?:/[a-zA-Z0-9_.-]+)+", path)
                 and not {".", ".."}.intersection(path.split("/")), "Invalid repository or input path.")
    else:
        _require(d["repo"] == d["path"] == "", "Remove the input when reading is disabled.")
    for key, lower, upper in (("max_tokens", 256 if "delegate" in tools else 128, 4096),
                              ("timeout_s", 30, 1800), ("interval_min", 0, 43200)):
        _require(type(d[key]) is int and lower <= d[key] <= upper, "Invalid budget or schedule.")


def _agent(row):
    return json.loads(row["definition"]) | {field: row[field] for field in (
        "id", "revision", "created_at", "updated_at", "next_at")}


def _elapsed(row, now):
    return row["elapsed_s"] + (0 if row["active_since"] is None else max(0, now - row["active_since"]))


def _run(row, now):
    return {field: row[field] for field in _PUBLIC} | {
        "definition": json.loads(row["definition"]), "elapsed_s": _elapsed(row, now)}


def _event(db, rid, now, kind, message, *, actor="root", data=None):
    db.execute("""INSERT INTO events
                  SELECT ?, COALESCE(MAX(seq),0)+1, ?, ?, ?, ?, ? FROM events WHERE run_id=?""",
               (rid, now, actor, kind, message, canonical(data or {}), rid))


def _transition(db, row, now, status, message="", *, error=""):
    resume = row["status"] if status == "paused" else None
    active = now if status in ("running", "publishing") else None
    finished = now if status in _TERMINAL else None
    db.execute("""UPDATE runs SET status=?, resume_state=?, elapsed_s=?, active_since=?,
                  finished_at=?, error=? WHERE id=?""",
               (status, resume, _elapsed(row, now), active, finished, error, row["id"]))
    _event(db, row["id"], now, "error" if error else "status",
           error or message or status.replace("_", " ").capitalize(), data={"status": status})


def _enqueue(db, agent_id, revision, definition, now, trigger):
    rid = uuid4().hex
    db.execute("""INSERT INTO runs(id,agent_id,revision,definition,trigger,status,created_at,cost_usd)
                  VALUES(?,?,?,?,?,'queued',?,?)""",
               (rid, agent_id, revision, canonical(definition), trigger, now,
                None if definition["model"] == "astra" else 0.0))
    _event(db, rid, now, "status", "Queued", data={"status": "queued"})
    return rid


def _owned(db, owner, rid):
    _require(type(rid) is str and re.fullmatch(_ID, rid), "Run not found.")
    row = db.execute("""SELECT runs.* FROM runs JOIN agents ON agents.id=runs.agent_id
                        WHERE agents.owner=? AND runs.id=?""", (owner, rid)).fetchone()
    _require(row, "Run not found.")
    return row


_LATEST = """SELECT a.*, r.definition FROM agents a JOIN revisions r
             ON a.id=r.agent_id AND a.revision=r.revision WHERE NOT a.deleted"""


def _latest(db, owner, aid, revision):
    row = db.execute(_LATEST + " AND owner=? AND id=?", (owner, aid)).fetchone()
    _require(row, "Agent not found.")
    _require(type(revision) is int and revision == row["revision"], "Agent changed. Refresh and try again.")
    return row


def _save(db, owner, body, now):
    d = body["definition"]
    _validate(d)
    next_at = now + 60 * d["interval_min"] if d["interval_min"] else None
    if "id" in body:
        aid = body["id"]
        _require(type(aid) is str and re.fullmatch(_ID, aid))
        revision = _latest(db, owner, aid, body["revision"])["revision"] + 1
        db.execute("UPDATE agents SET revision=?, updated_at=?, next_at=? WHERE id=?",
                   (revision, now, next_at, aid))
    else:
        aid, revision = uuid4().hex, 1
        db.execute("INSERT INTO agents(owner,id,revision,created_at,updated_at,next_at) VALUES(?,?,?,?,?,?)",
                   (owner, aid, revision, now, now, next_at))
    db.execute("INSERT INTO revisions VALUES(?,?,?)", (aid, revision, canonical(d)))
    return _agent(_latest(db, owner, aid, revision))


def _command(db, owner, route, body, now):
    if route == "/agents":
        _require(body.keys() in ({"key", "definition"}, {"key", "definition", "id", "revision"}))
        return _save(db, owner, body, now)
    match = _ROUTE.fullmatch(route)
    _require(match)
    resource, target, action = match.groups()
    if resource == "agents":
        _require(action in ("delete", "run") and (body.keys() == {"key", "revision"}
                 or action == "run" and body.keys() == {"key", "revision", "objective"}))
        agent = _latest(db, owner, target, body["revision"])
        if action == "delete":
            db.execute("UPDATE agents SET deleted=1,next_at=NULL WHERE id=?", (target,))
            return {"deleted": True}
        definition = json.loads(agent["definition"])
        if "objective" in body:
            _text(body["objective"], 4000)
            definition["objective"] = body["objective"]
        target = _enqueue(db, target, agent["revision"], definition, now, "manual")
    else:
        _require(body.keys() == {"key"})
        row = _owned(db, owner, target)
        current = row["status"]
        if action == "rerun":
            target = _enqueue(db, row["agent_id"], row["revision"], json.loads(row["definition"]), now, action)
        elif action == "pause" and current in ("queued", "running"):
            _transition(db, row, now, "paused")
        elif action == "resume" and current == "paused":
            _transition(db, row, now, row["resume_state"], "Resumed")
        elif action == "cancel" and current in ("queued", "running", "paused", "waiting_approval"):
            _transition(db, row, now, "cancelled")
        elif action == "approve" and current == "waiting_approval":
            db.execute("UPDATE runs SET approved=1 WHERE id=?", (target,))
            _transition(db, row, now, "queued", "Approved for release")
        elif action == "reject" and current == "waiting_approval":
            _transition(db, row, now, "rejected")
        else:
            raise StudioError("Action unavailable for this run. Refresh and try again.")
    return _run(_owned(db, owner, target), now)


def _open_private(path):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and info.st_nlink == 1 and not info.st_mode & 0o077, "Unsafe database file.")
        return fd
    except Exception:
        os.close(fd)
        raise


class StudioStore:
    """One owner process and thread-safe access to a dedicated SQLite file."""

    def __init__(self, path: Path, *, clock=time.time):
        path = Path(path)
        parent = path.parent.lstat()
        _require(path.is_absolute() and stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid()
                 and not parent.st_mode & 0o077, "Expected a private database directory.")
        self._clock = clock
        self._lock = threading.Lock()
        self._db = None
        # flock on the SQLite file itself conflicts with SQLite's locks on macOS.
        self._fd = _open_private(path.with_name(path.name + ".lock"))
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.close(_open_private(path))
            self._db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA trusted_schema=OFF")
            self._db.execute("PRAGMA synchronous=FULL")
            with self._transaction() as db:
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if not app and not version and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                    for statement in _SCHEMA:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={_APP}")
                    db.execute("PRAGMA user_version=1")
                else:
                    _require((app, version) == (_APP, 1), "Unsupported database.")
                # Interrupted generation cannot be resumed from a text fragment.
                # A publisher may have committed externally before losing its response.
                interrupted = db.execute("""SELECT * FROM runs WHERE status IN ('running','publishing')
                    OR resume_state='running'""").fetchall()
                for row in interrupted:
                    message = "Worker restarted during generation. Start a new run to retry."
                    if row["status"] == "publishing":
                        message = "Publication outcome unknown. Check native records before retrying."
                        db.execute("UPDATE agents SET next_at=NULL WHERE id=?", (row["agent_id"],))
                    # Recovery time may be hours later. Charge only the active
                    # time observed through the last committed checkpoint.
                    at, = db.execute("SELECT at FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                                     (row["id"],)).fetchone()
                    recovered = dict(row, elapsed_s=_elapsed(row, at), active_since=None)
                    _transition(db, recovered, clock(), "failed", error=message)
        except Exception:
            self.close()
            raise

    def close(self):
        with self._lock:
            if self._fd is not None:
                if self._db is not None:
                    self._db.close()
                os.close(self._fd)
                self._fd = None

    @contextmanager
    def _transaction(self):
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def state(self, owner):
        _text(owner, 256)
        with self._transaction() as db:
            agents = db.execute(_LATEST + " AND owner=? ORDER BY updated_at DESC, a.rowid DESC", (owner,))
            now = self._clock()
            # Keep all nonterminal controls accessible plus recent history. Older
            # details remain in the database and can be fetched with their run ID.
            runs = db.execute("""SELECT r.* FROM runs r JOIN agents a ON r.agent_id=a.id
                WHERE a.owner=? AND (r.finished_at IS NULL OR r.id IN (
                    SELECT t.id FROM runs t JOIN agents b ON b.id=t.agent_id WHERE b.owner=?
                    ORDER BY t.created_at DESC, t.rowid DESC LIMIT 100))
                ORDER BY r.created_at DESC, r.rowid DESC""", (owner, owner))
            return dict(agents=[_agent(a) for a in agents], runs=[_run(r, now) for r in runs])

    def detail(self, owner, run_id):
        _text(owner, 256)
        with self._transaction() as db:
            result = _run(_owned(db, owner, run_id), self._clock())
            result["events"] = [dict(e) | {"data": json.loads(e["data"])} for e in db.execute(
                "SELECT seq,at,actor,kind,message,data FROM events WHERE run_id=? ORDER BY seq", (run_id,))]
            return result

    def mutate(self, owner, route, body):
        _text(owner, 256)
        _require(type(route) is str and type(body) is dict and type(body.get("key")) is str
                 and re.fullmatch(_ID, body["key"]))
        try:
            digest = sha256(canonical([route, body]).encode()).hexdigest()
        except (ValueError, TypeError, RecursionError):
            raise StudioError("Invalid request.") from None
        with self._transaction() as db:
            previous = db.execute("SELECT digest,response FROM requests WHERE owner=? AND key=?",
                                  (owner, body["key"])).fetchone()
            if previous:
                _require(previous["digest"] == digest, "Request key already used for another operation.")
                return json.loads(previous["response"])
            result = _command(db, owner, route, body, self._clock())
            db.execute("INSERT INTO requests VALUES(?,?,?,?)", (owner, body["key"], digest, canonical(result)))
            return result

    def tick(self):
        """Schedule one occurrence when idle, skipping missed or overlapping slots."""
        with self._transaction() as db:
            now = self._clock()
            for row in db.execute(_LATEST + " AND next_at<=? ORDER BY next_at", (now,)).fetchall():
                d = json.loads(row["definition"])
                period = d["interval_min"] * 60
                due = row["next_at"]
                next_at = due + period * (1 + int((now - due) // period))
                db.execute("UPDATE agents SET next_at=? WHERE id=?", (next_at, row["id"]))
                if not db.execute("SELECT 1 FROM runs WHERE agent_id=? AND finished_at IS NULL",
                                  (row["id"],)).fetchone():
                    _enqueue(db, row["id"], row["revision"], d, now, "schedule")

    def take(self):
        with self._transaction() as db:
            if db.execute("""SELECT 1 FROM runs WHERE status IN ('running','publishing')
                         OR resume_state='running'""").fetchone():
                return None
            row = db.execute("""SELECT r.*,a.owner FROM runs r JOIN agents a ON r.agent_id=a.id
                                WHERE status='queued' ORDER BY r.created_at,r.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            now = self._clock()
            db.execute("UPDATE runs SET started_at=COALESCE(started_at,?) WHERE id=?", (now, row["id"]))
            _transition(db, row, now, "running", "Finalizing approved result" if row["approved"] else "Running")
            return _run(_owned(db, row["owner"], row["id"]), now) | {
                "owner": row["owner"], "approved": bool(row["approved"])}

    def status(self, run_id):
        with self._transaction() as db:
            row = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
            _require(row, "Run not found.")
            return row["status"]

    def emit(self, run_id, actor, kind, message, data=None):
        """False means the worker lost a race with pause/cancellation. Check before retry."""
        with self._transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row or row["status"] not in ("running", "publishing"):
                return False
            d = json.loads(row["definition"])
            _require(actor == "root" or actor == "specialist" and "delegate" in d["tools"])
            _require(type(data) in (dict, type(None)))
            _require(type(kind) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", kind))
            _require(type(message) is str and len(message) <= 65536)
            if kind in ("output", "result") and actor == "root":
                _require(not row["approved"] and row["status"] == "running")
                output = message if kind == "result" else row["output"] + message
                _require(len(output) <= 65536, "Run output exceeded limit.")
                db.execute("UPDATE runs SET output=? WHERE id=?", (output, run_id))
            if kind == "usage":
                _require(data is not None)
                incoming, outgoing = data.get("input_tokens"), data.get("output_tokens")
                cost = data.get("cost_usd")
                _require(all(type(n) is int and 0 <= n <= 10**9 for n in (incoming, outgoing)))
                _require(row["output_tokens"] + outgoing <= d["max_tokens"], "Output token budget exceeded.")
                _require(cost is None or type(cost) in (int, float) and 0 <= cost and math.isfinite(cost))
                db.execute("""UPDATE runs SET input_tokens=input_tokens+?, output_tokens=output_tokens+?,
                              cost_usd=cost_usd+? WHERE id=?""", (incoming, outgoing, cost, run_id))
            _event(db, run_id, self._clock(), kind, message, actor=actor, data=data)
            return True

    def finish(self, run_id, status, error=""):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row or row["status"] not in ("running", "publishing"):
                return False
            d = json.loads(row["definition"])
            if status != "failed":
                if row["status"] == "publishing":
                    expected = "completed"
                elif d["approval"] and not row["approved"]:
                    expected = "waiting_approval"
                else:
                    expected = "publishing" if "publish" in d["tools"] else "completed"
                if status != expected or not row["output"].strip():
                    return False
            if status == "failed" and row["status"] == "publishing":
                db.execute("UPDATE agents SET next_at=NULL WHERE id=?", (row["agent_id"],))
            _transition(db, row, self._clock(), status, error=error)
            return True
