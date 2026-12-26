"""Console mirror and private ingress for snapshots and local harness polling."""
from contextlib import contextmanager
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import threading
import time

from .models import parse_json
from .chat_commands import Commands
from .chat_graph import attach_links, validate_links
from .studio_store import StudioError, _open_private

_ID = re.compile("[a-f0-9]{32}")
_CLOSED = {"failed", "completed", "cancelled"}
_ACTIVE = {"queued", "running", "publishing"}
_KINDS = {"input", "plan", "s1", "s2", "s3", "coder", "sandbox", "answer", "pipeline"}


def _validate(data):
    cid = data["id"]
    turn = data["turn"]
    tid = turn["id"]
    if not (_ID.fullmatch(cid) and _ID.fullmatch(tid) and cid == turn["conversation_id"]
            and type(data["sequence"]) is int and 0 < data["sequence"] < 2**63
            and 0 < len(data["title"]) <= 72 and 0 < len(data["model"]) <= 200
            and turn["status"] in _ACTIVE | _CLOSED and 0 < len(turn["nodes"]) <= len(_KINDS)
            and type(turn["created_at"]) in (int, float)
            and type(turn["prompt"]) is str and len(turn["prompt"]) <= 4000):
        raise ValueError
    seen = set()
    links = {}
    for node in turn["nodes"]:
        nid = node["id"]
        kind = nid.removeprefix(tid + ":")
        if (kind == nid or kind not in _KINDS or nid in seen or node["status"] not in _ACTIVE | _CLOSED
                or not all(type(node[k]) is str for k in ("text", "label", "task"))
                or type(node["parents"]) is not list or len(node["parents"]) > 3):
            raise ValueError
        for parent in node["parents"]:
            if parent not in seen and not (kind == "input" and re.fullmatch("[0-9a-f]{32}:answer", parent)):
                raise ValueError
        if "native" in node and kind != "pipeline":
            links[kind] = node["native"]
        elif "native" in node:
            native = node["native"]
            if (kind != "pipeline" or native["project"] != "pam-chat" or native["pipeline"] != "run-" + cid[:16]
                    or native["repo"] != "in-" + cid[:16] or native["path"] != "/turn.json"
                    or not all(_ID.fullmatch(native[k]) for k in ("commit", "job") if k in native)):
                raise ValueError
        seen.add(nid)
    if links:
        validate_links(cid, turn["nodes"], links, complete=turn["status"] == "completed")


class Mirror:
    def __init__(self, path):
        os.close(_open_private(path))
        self.commands = Commands()
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("""CREATE TABLE IF NOT EXISTS events(
            cid TEXT, tid TEXT PRIMARY KEY, title TEXT, model TEXT, seq INTEGER,
            created REAL, received REAL, status TEXT, turn TEXT)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS history ON events(cid,created)")
        self.db.execute("CREATE TABLE IF NOT EXISTS agent_links(tid TEXT PRIMARY KEY, links TEXT)")

    def close(self):
        self.db.close()

    def update(self, data):
        _validate(data)
        turn = data["turn"]
        with self.lock, self.db as db:
            row = db.execute("SELECT * FROM events WHERE tid=?", (turn["id"],)).fetchone()
            if row:
                if row["cid"] != data["id"] or row["model"] != data["model"]:
                    raise ValueError
                if row["seq"] >= data["sequence"] or row["status"] in _CLOSED:
                    return
            db.execute("INSERT OR REPLACE INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                       (data["id"], turn["id"], data["title"], data["model"], data["sequence"],
                        turn["created_at"], time.time(), turn["status"], json.dumps(turn)))

    def backfill(self, data):
        """Attach verified PPS metadata without replacing the original terminal snapshot."""
        cid, tid, links = data["id"], data["turn_id"], data["agents"]
        if not (_ID.fullmatch(cid) and _ID.fullmatch(tid)):
            raise ValueError
        with self.lock, self.db as db:
            row = db.execute("SELECT * FROM events WHERE cid=? AND tid=?", (cid, tid)).fetchone()
            if not row or row["status"] != "completed":
                raise ValueError
            turn = json.loads(row["turn"])
            nodes = turn["nodes"]
            legacy = nodes[-1].get("native", {})
            if (nodes[-1]["id"] != tid + ":pipeline" or legacy.get("pipeline") != "run-" + cid[:16]
                    or not _ID.fullmatch(data["legacy"]) or legacy.get("commit") != data["legacy"]
                    or legacy.get("job") != data["legacy"] or any("native" in n for n in nodes[:-1])):
                raise ValueError
            packet = dict(conversation_id=cid, turn_id=tid, model=row["model"], mode=turn["mode"],
                          prompt=turn["prompt"], nodes=nodes[:-1])
            raw = json.dumps(packet, ensure_ascii=False, sort_keys=True).encode()
            if data["digest"] != sha256(raw).hexdigest():
                raise ValueError
            validate_links(cid, nodes, links, complete=True)
            old = db.execute("SELECT links FROM agent_links WHERE tid=?", (tid,)).fetchone()
            if old and json.loads(old["links"]) != links:
                raise ValueError
            db.execute("INSERT OR IGNORE INTO agent_links VALUES(?,?)", (tid, json.dumps(links)))

    @staticmethod
    def _summary(row):
        status = row["status"]
        if status in _ACTIVE and time.time() - row["received"] > 360:
            status = "interrupted"
        return dict(id=row["cid"], title=row["title"], updated_at=row["received"], status=status, model=row["model"])

    def read(self, cid=None):
        with self.lock:
            if cid is None:
                rows = self.db.execute("""SELECT cid,title,model,status,received FROM (
                    SELECT cid,title,model,status,received,
                    row_number() OVER(PARTITION BY cid ORDER BY created DESC) AS n FROM events)
                    WHERE n=1 ORDER BY received DESC""")
                return {"conversations": [self._summary(r) for r in rows], "harness": self.commands.status()}
            rows = self.db.execute("""SELECT events.*,agent_links.links FROM events
                                      LEFT JOIN agent_links USING(tid) WHERE cid=? ORDER BY created""",
                                   (cid,)).fetchall()
            if not rows:
                raise StudioError("Conversation unavailable.")
            turns = []
            for row in rows:
                turn = json.loads(row["turn"])
                if row["links"]:
                    attach_links(cid, turn["nodes"], json.loads(row["links"]), complete=True)
                if self._summary(row)["status"] == "interrupted":
                    turn.update(status="interrupted", error="Updates stopped. Check the harness and native job.")
                    for node in turn["nodes"]:
                        if node["status"] in _ACTIVE:
                            node["status"] = "interrupted"
                turns.append(turn)
            return dict(self._summary(rows[-1]), turns=turns)


class _Receive(BaseHTTPRequestHandler):
    timeout = 6

    def log_message(self, *args):
        pass

    def _status(self, code, data=None):
        raw = json.dumps(data).encode() if data is not None else b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        if raw:
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def do_POST(self):
        h = self.headers
        keys = h.get_all("X-Pam-Ingress", [])
        if (len(keys) != 1 or not keys[0].isascii() or not hmac.compare_digest(keys[0], self.server.key)
                or "Origin" in h or "Transfer-Encoding" in h or "Content-Encoding" in h
                or self.path not in ("/snapshot", "/check", "/backfill", "/poll")):
            return self._status(403)
        try:
            sizes = h.get_all("Content-Length", [])
            if len(sizes) != 1 or not sizes[0].isdigit() or int(sizes[0]) > 2 << 20:
                raise ValueError
            if self.path != "/check":
                raw = self.rfile.read(int(sizes[0]))
                if len(raw) != int(sizes[0]):
                    raise ValueError
                data = parse_json(raw.decode())
                if self.path == "/poll":
                    return self._status(200, self.server.mirror.commands.poll(data))
                if self.path == "/backfill":
                    self.server.mirror.backfill(data)
                else:
                    self.server.mirror.update(data)
        except (ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError):
            return self._status(400)
        except Exception:
            return self._status(503)
        self._status(204)


@contextmanager
def ingress(path, key, port=18451):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid chat ingress credential.")
    with ThreadingHTTPServer(("127.0.0.1", port), _Receive) as server:
        server.key = key
        server.mirror = Mirror(path)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()
            server.mirror.close()
