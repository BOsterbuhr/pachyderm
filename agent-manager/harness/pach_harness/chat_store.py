"""One private conversation log. Each stored edge records a real dependency."""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from uuid import uuid4

from .studio_model import ModelError
from .studio_store import _open_private


class ChatError(ValueError):
    """Safe, fixed messages that can be shown in the browser."""


class Stopped(Exception):
    pass


_ID = re.compile(r"[a-f0-9]{32}")
_ACTIVE = ("running", "queued")
_APPLICATION = 0x50414D43
_FIELDS = "id,conversation_id,prompt,mode,created_at,finished_at,status,error,nodes"


def _require(value, message="Invalid chat request."):
    if not value:
        raise ChatError(message)


def _text(value, limit):
    return (type(value) is str and 0 < len(value) <= limit and bool(value.strip())
            and "\x00" not in value and not re.search(r"[\ud800-\udfff]", value))


def _node(nid, label, task, parents, now):
    return dict(id=nid, label=label, task=task, parents=parents, started_at=now,
                finished_at=None, status="running", text="", input_tokens=None, output_tokens=None)


def _record(row):
    result = dict(row)
    result["nodes"] = json.loads(row["nodes"])
    return result


def _finish(db, turn, status, error=""):
    now = time.time()
    for node in turn["nodes"]:
        if node["status"] in _ACTIVE:
            node.update(status=status, finished_at=now)
    db.execute("UPDATE turns SET status=?,error=?,finished_at=?,nodes=? WHERE id=?",
               (status, error, now, json.dumps(turn["nodes"]), turn["id"]))
    db.execute("UPDATE chats SET updated_at=?,status=? WHERE id=?",
               (now, status, turn["conversation_id"]))


class Chat:
    """One worker for the shared CPU model. Store no API keys or ephemeral endpoints."""

    def __init__(self, directory, config, *, provider, remote, runner=None):
        path = Path(directory).absolute()
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        s = path.lstat()
        _require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and s.st_mode & 0o077 == 0,
                 "Chat needs a private directory owned by this user (mode 0700).")
        if runner is None:
            from .chat_model import run_turn
            runner = run_turn
        self.runner = runner
        self.config = config
        self.provider = provider
        self.remote = remote
        endpoint = "pilot-qwen" if config["local_qwen"] else config["endpoint"]
        self.scope = sha256(json.dumps([endpoint, config["model"]]).encode()).hexdigest()
        self.cv = threading.Condition()
        self.closing = False
        self.worker = threading.Thread(target=self._work, name="chat-worker", daemon=True)
        self.fd = _open_private(path / "chat.lock")
        self.db = None
        try:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ChatError("Chat is already using this directory. Open its terminal link or stop it first.") from None
            file = path / "conversations.sqlite3"
            os.close(_open_private(file))
            self.db = sqlite3.connect(file.as_uri() + "?mode=rw", uri=True, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA trusted_schema=OFF")
            self.db.execute("PRAGMA foreign_keys=ON")
            self._initialize()
            self.worker.start()
        except BaseException:
            if self.db is not None:
                self.db.close()
            os.close(self.fd)
            raise

    def _initialize(self):
        with self.db as db:
            app = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not app and not version and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                db.execute("BEGIN IMMEDIATE")
                db.execute(f"PRAGMA application_id={_APPLICATION}")
                db.execute("PRAGMA user_version=1")
                db.execute("""CREATE TABLE chats (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL,
                    updated_at REAL NOT NULL, status TEXT NOT NULL)""")
                db.execute("""CREATE TABLE turns (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES chats(id),
                    request_key TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
                    prompt TEXT NOT NULL, mode TEXT NOT NULL, created_at REAL NOT NULL,
                    finished_at REAL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    nodes TEXT NOT NULL)""")
                db.execute("CREATE INDEX history ON turns(conversation_id)")
                db.execute("CREATE INDEX ready ON turns(status)")
            else:
                _require((app, version) == (_APPLICATION, 1), "Unsupported chat database.")
            for row in db.execute(f"SELECT {_FIELDS} FROM turns WHERE status IN ('queued','running')").fetchall():
                _finish(db, _record(row), "failed", "Chat was interrupted. Send a new message to continue.")

    def close(self):
        with self.cv:
            self.closing = True
            self.cv.notify_all()
        self.worker.join()
        with self.cv, self.db as db:
            for row in db.execute(f"SELECT {_FIELDS} FROM turns WHERE status IN ('queued','running')").fetchall():
                _finish(db, _record(row), "cancelled")
        self.db.close()
        os.close(self.fd)

    def state(self):
        with self.cv:
            rows = self.db.execute("""SELECT id,title,updated_at,status FROM chats
                                      WHERE scope=? ORDER BY updated_at DESC""", (self.scope,))
            return dict(model=self.config["model"], provider=self.provider, remote=self.remote,
                        conversations=[dict(row) for row in rows])

    def _chat(self, cid):
        _require(type(cid) is str and _ID.fullmatch(cid))
        row = self.db.execute("SELECT id,title,updated_at,status FROM chats WHERE id=? AND scope=?",
                              (cid, self.scope)).fetchone()
        _require(row, "Conversation unavailable for this model.")
        return dict(row)

    def detail(self, cid):
        with self.cv:
            chat = self._chat(cid)
            rows = self.db.execute(f"SELECT {_FIELDS} FROM turns WHERE conversation_id=? ORDER BY rowid", (cid,))
            return dict(chat, turns=[_record(row) for row in rows])

    def submit(self, body):
        _require(body.keys() == {"key", "conversation_id", "prompt", "mode"})
        key, cid, mode, prompt = (body[k] for k in ("key", "conversation_id", "mode", "prompt"))
        _require(type(key) is str and _ID.fullmatch(key) and mode in ("auto", "team", "direct"))
        _require(_text(prompt, 4000), "Enter a message of 1 to 4,000 characters.")
        _require(cid is None or type(cid) is str and _ID.fullmatch(cid))
        digest = sha256(json.dumps([self.scope, cid, prompt, mode]).encode()).hexdigest()
        with self.cv, self.db as db:
            _require(not self.closing and self.worker.is_alive(), "Restart the chat command to continue.")
            previous = db.execute("SELECT conversation_id,digest FROM turns WHERE request_key=?", (key,)).fetchone()
            if previous:
                _require(previous["digest"] == digest, "Submission key was already used.")
                return self.detail(previous["conversation_id"])
            _require(db.execute("SELECT count(*) FROM turns WHERE status IN ('running','queued')").fetchone()[0] < 10,
                     "The model queue is full. Wait for a reply and try again.")
            tid, now = uuid4().hex, time.time()
            if cid is None:
                cid = uuid4().hex
                title = " ".join(prompt.split())[:72]
                db.execute("INSERT INTO chats VALUES(?,?,?,?,'queued')", (cid, self.scope, title, now))
            else:
                _require(self._chat(cid)["status"] not in _ACTIVE, "Wait for the current answer or stop it first.")
                db.execute("UPDATE chats SET status='queued',updated_at=? WHERE id=?", (now, cid))
            prev = db.execute("""SELECT id FROM turns WHERE conversation_id=? AND status='completed'
                                 ORDER BY rowid DESC LIMIT 1""", (cid,)).fetchone()
            parents = [prev["id"] + ":answer"] if prev else []
            node = _node(tid + ":input", "You", prompt, parents, now)
            node.update(text=prompt, status="completed", finished_at=now)
            db.execute("""INSERT INTO turns(id,conversation_id,request_key,digest,prompt,mode,created_at,status,nodes)
                          VALUES(?,?,?,?,?,?,?,'queued',?)""",
                       (tid, cid, key, digest, prompt, mode, now, json.dumps([node])))
            self.cv.notify()
            return self.detail(cid)

    def stop(self, cid, body):
        _require(body.keys() == {"turn_id"} and type(body["turn_id"]) is str and _ID.fullmatch(body["turn_id"]))
        with self.cv, self.db as db:
            self._chat(cid)
            row = db.execute(f"SELECT {_FIELDS} FROM turns WHERE conversation_id=? AND id=?",
                             (cid, body["turn_id"])).fetchone()
            _require(row, "Turn unavailable.")
            if row["status"] in _ACTIVE:
                _finish(db, _record(row), "cancelled")
            return self.detail(cid)

    def _take(self):
        with self.db as db:
            row = db.execute(f"SELECT {_FIELDS} FROM turns WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not row:
                return None
            turn = _record(row)
            cid = turn["conversation_id"]
            db.execute("UPDATE turns SET status='running' WHERE id=?", (turn["id"],))
            db.execute("UPDATE chats SET status='running' WHERE id=?", (cid,))
            rows = db.execute("""SELECT prompt,nodes FROM turns WHERE conversation_id=? AND status='completed'
                                 ORDER BY rowid DESC LIMIT 6""", (cid,)).fetchall()
            history = []
            for old in reversed(rows):
                history.append(dict(role="user", content=old["prompt"]))
                history.append(dict(role="assistant", content=json.loads(old["nodes"])[-1]["text"]))
            return turn, history

    def _work(self):
        while True:
            with self.cv:
                if self.closing:
                    return
                item = self._take()
                if item is None:
                    self.cv.wait()
                    continue
            self._execute(*item)

    def _execute(self, turn, history):
        tid = turn["id"]
        nodes = {"input": turn["nodes"][0]}
        deadline = time.monotonic() + 300
        last_save = 0

        def active():
            return self.db.execute("SELECT status FROM turns WHERE id=?", (tid,)).fetchone()[0] == "running"

        def check():
            with self.cv:
                if self.closing or not active():
                    raise Stopped()
                if time.monotonic() >= deadline:
                    raise ModelError("Turn timed out. Try a shorter request.")

        def emit(kind, nid, data):
            nonlocal last_save
            with self.cv:
                check()
                if kind == "start":
                    # Only the harness assigns IDs. A parent must already be complete in this turn.
                    _require(nid not in nodes and nid in ("plan", "s1", "s2", "s3", "answer"))
                    _require(all(n["status"] == "completed" for n in nodes.values()) and "answer" not in nodes)
                    parents = data["parents"] or ["input"]
                    _require(all(p in nodes for p in parents) and len(set(parents)) == len(parents))
                    node = _node(tid + ":" + nid, data["label"], data["task"],
                                 [nodes[p]["id"] for p in parents], time.time())
                    nodes[nid] = node
                    turn["nodes"].append(node)
                else:
                    node = nodes[nid]
                    _require(node["status"] == "running")
                    if kind == "delta":
                        node["text"] += data["text"]
                        _require(len(node["text"]) <= 70000)
                        if time.monotonic() - last_save < 0.10:
                            return
                    else:
                        _require(kind == "done" and node["text"].strip())
                        node.update(status="completed", finished_at=time.time(),
                                    input_tokens=data["input_tokens"], output_tokens=data["output_tokens"])
                with self.db as db:
                    db.execute("UPDATE turns SET nodes=? WHERE id=?", (json.dumps(turn["nodes"]), tid))
                last_save = time.monotonic()

        try:
            self.runner(prompt=turn["prompt"], history=history, mode=turn["mode"],
                        config=self.config, emit=emit, check=check)
            check()
            _require("answer" in nodes and nodes["answer"]["status"] == "completed")
            status, error = "completed", ""
        except Stopped:
            status, error = "cancelled", ""
        except ModelError as exc:
            status, error = "failed", str(exc)
        except Exception:
            status, error = "failed", "The turn failed. Check the model connection and try again."
        with self.cv, self.db as db:
            if active():
                _finish(db, turn, status, error)
