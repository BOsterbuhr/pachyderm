"""Host-only run control. Trusted peers supply identities and verified receipt pins.

Local reservations and optional simulated turns share a transaction boundary
with suspension and publication. Neither grants Pachyderm permissions.
"""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from .manager import canonical
from .native_identity import Principal
from .tree import AgentTree, MAX_AGENTS, MAX_DEPTH, TOOLS


_APP = 0x50414D52  # PAMR
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_KEY = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_PIN = r"[a-f0-9]{64}"
_ID = r"[a-f0-9]{32}"
_DEFAULT = ["complete", "inspect_agent", "list_agents", "pfs_get", "pps_inspect", "spawn_agent"]
_SCHEMA = (
    """CREATE TABLE revisions (
        tenant TEXT NOT NULL, project TEXT NOT NULL, pin TEXT NOT NULL, scope TEXT NOT NULL,
        PRIMARY KEY(tenant,project,pin))""",
    """CREATE TABLE runs (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL,
        root TEXT NOT NULL, parent TEXT, depth INTEGER NOT NULL, revision TEXT NOT NULL,
        request_key TEXT NOT NULL, request_hash TEXT NOT NULL, scope TEXT NOT NULL,
        budget INTEGER NOT NULL CHECK(budget BETWEEN 1 AND 100),
        state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','suspended','completed')),
        PRIMARY KEY(tenant,project,run_id), UNIQUE(tenant,project,request_key),
        FOREIGN KEY(tenant,project,revision) REFERENCES revisions,
        FOREIGN KEY(tenant,project,root) REFERENCES runs,
        FOREIGN KEY(tenant,project,parent) REFERENCES runs)""",
    """CREATE TABLE attempts (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
        request_key TEXT NOT NULL, operation TEXT NOT NULL, payload TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0, holder TEXT, expires REAL, receipt TEXT,
        PRIMARY KEY(tenant,project,run_id,attempt_id), UNIQUE(tenant,project,run_id,request_key),
        FOREIGN KEY(tenant,project,run_id) REFERENCES runs)""",
    """CREATE TRIGGER fixed_run BEFORE UPDATE OF root,parent,depth,revision,request_key,
        request_hash,scope,budget ON runs BEGIN SELECT RAISE(ABORT,'immutable run'); END""",
    *(f"""CREATE TRIGGER fixed_revision_{op} BEFORE {op} ON revisions
           BEGIN SELECT RAISE(ABORT,'immutable revision'); END""" for op in ("UPDATE", "DELETE")),
)


# Each bound root has a single local simulation. A rejected tool consumes a
# turn but creates no checkpoint. Redelivery records never consume a turn.
_STEPS = (
    """CREATE TABLE step_trees (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL,
        admission TEXT NOT NULL, checkpoint INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL, record_hash TEXT NOT NULL, PRIMARY KEY(tenant,project,run_id),
        FOREIGN KEY(tenant,project,run_id) REFERENCES runs)""",
    """CREATE TABLE step_calls (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL,
        call_id TEXT NOT NULL, actor TEXT NOT NULL, request_hash TEXT NOT NULL,
        receipt TEXT, event TEXT, seq INTEGER, at TEXT NOT NULL,
        CHECK ((receipt IS NULL) = (event IS NULL) AND (event IS NULL) = (seq IS NULL)),
        PRIMARY KEY(tenant,project,run_id,call_id), UNIQUE(tenant,project,run_id,seq),
        FOREIGN KEY(tenant,project,run_id) REFERENCES step_trees)""",
    """CREATE TABLE step_deliveries (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL,
        call_id TEXT NOT NULL, delivery_id TEXT PRIMARY KEY NOT NULL, at TEXT NOT NULL,
        FOREIGN KEY(tenant,project,run_id,call_id) REFERENCES step_calls)""",
)


def _request_hash(goal, revision, budget, parent=None, requested=None):
    return sha256(canonical([goal, revision, budget, parent, requested]).encode()).hexdigest()


class ControlError(ValueError):
    """Only fixed codes are safe to expose through a transport."""


def _require(ok, code="invalid"):
    if not ok:
        raise ControlError(code)


def _matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value)


def _scope(tools):
    _require(type(tools) in (list, tuple) and 1 <= len(tools) <= len(TOOLS)
             and all(type(t) is str and t in TOOLS for t in tools)
             and len(set(tools)) == len(tools) and "complete" in tools)
    return sorted(tools)


def _auth(principal, *, read=False):
    _require(type(principal) is Principal and _matches(principal.tenant, _LABEL)
             and _matches(principal.project, _LABEL) and _matches(principal.subject, r"[!-~]{1,255}")
             and _matches(principal.principal, r"[!-~]{1,259}")
             and (principal.role == "manager" or read and principal.role == "observer"), "denied")
    return principal.tenant, principal.project


def _run(db, scope, run_id, *, active=False):
    _require(_matches(run_id, _ID))
    row = db.execute("SELECT * FROM runs WHERE tenant=? AND project=? AND run_id=?",
                     (*scope, run_id)).fetchone()
    _require(row, "denied")
    _require(not active or row["state"] == "active", "conflict")
    return row


def _record_hash(db, key, checkpoint, state, admission):
    # Detect inconsistent local records, including lost rejection charges.
    # The 100-turn cap bounds this scan. Repeated deliveries are not turns.
    digest = sha256(canonical([key, checkpoint]).encode())
    digest.update(state.encode())
    for call in db.execute("""SELECT call_id,actor,request_hash,receipt,event,seq,at FROM step_calls
                              WHERE tenant=? AND project=? AND run_id=? ORDER BY call_id""", key):
        digest.update(canonical(tuple(call)).encode())
    if admission.startswith("leased-"):
        from .turn_lease import _bind_history
        _bind_history(db, key, checkpoint, admission, digest)
    return digest.hexdigest()


def _update_lease_hash(db, key, tree):
    # Only after checking the old hash under the same writer lock.
    digest = _record_hash(db, key, tree["checkpoint"], tree["state"], tree["admission"])
    db.execute("""UPDATE step_trees SET record_hash=? WHERE tenant=? AND project=? AND run_id=?""",
               (digest, *key))


def _checked_tree(db, row):
    key = row["tenant"], row["project"], row["root"]
    tree = db.execute("SELECT * FROM step_trees WHERE tenant=? AND project=? AND run_id=?", key).fetchone()
    if tree:
        if tree["record_hash"] != _record_hash(db, key, tree["checkpoint"], tree["state"], tree["admission"]):
            raise RuntimeError("Inconsistent companion checkpoint")
        state = json.loads(tree["state"])
        completed = all(a["status"] == "completed" for a in state["agents"])
        if completed != (row["state"] == "completed"):
            raise RuntimeError("Inconsistent companion completion")
    return tree


def _summary(db, row):
    # Every child and logical attempt costs one, including expired attempts.
    used = db.execute("""SELECT count(*)-1 + coalesce(sum((SELECT count(*) FROM attempts a
                            WHERE (a.tenant,a.project,a.run_id)=(r.tenant,r.project,r.run_id))),0)
                         FROM runs r WHERE tenant=? AND project=? AND root=?""",
                      (row["tenant"], row["project"], row["root"])).fetchone()[0]
    key = row["tenant"], row["project"], row["root"]
    result = {k: row[k] for k in ("run_id", "revision", "state", "budget")}
    tree = _checked_tree(db, row)
    if tree:
        used += db.execute("SELECT count(*) FROM step_calls WHERE tenant=? AND project=? AND run_id=?",
                           key).fetchone()[0]
        if row["state"] == "active":
            # A cancelled descendant or an exhausted actor can stop a tree
            # even if the root still has shared units. Exact retries remain safe.
            turn = AgentTree.turn_context(json.loads(tree["state"]), row["budget"] - used)
            if not turn or turn["remaining"] <= 0:
                result["state"] = "held"
    return result | {"remaining": row["budget"] - used}


def _pin(db, scope, revision, tools=None):
    _require(_matches(revision, _PIN))
    row = db.execute("SELECT scope FROM revisions WHERE tenant=? AND project=? AND pin=?",
                     (*scope, revision)).fetchone()
    if row:
        _require(tools is None or canonical(tools) == row["scope"], "conflict")
        return json.loads(row["scope"])
    tools = tools or _DEFAULT
    db.execute("INSERT INTO revisions VALUES (?,?,?,?)", (*scope, revision, canonical(tools)))
    return tools


def _open_for_work(db, scope, run):
    _require(run["state"] == "active" and _summary(db, run)["remaining"] > 0, "conflict")
    # Bound trees own all turns. A second controller cannot add a child
    # or publish a separate completion outside the simulation.
    _require(not db.execute("SELECT 1 FROM step_trees WHERE tenant=? AND project=? AND run_id=?",
                            (*scope, run["root"])).fetchone(), "conflict")
    closing_attempt = db.execute("""SELECT 1 FROM attempts WHERE tenant=? AND project=?
                                   AND run_id=? AND operation='complete'""",
                                 (*scope, run["run_id"])).fetchone()
    _require(not closing_attempt, "conflict")


class RunControl:
    """Use a separate local database in a private, operator-controlled directory."""

    def __init__(self, path, *, clock=time.time, existing=False):
        self.path, self.clock = Path(path), clock
        _require(self.path.is_absolute())
        parent = self.path.parent.lstat()
        _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid()
                 and not parent.st_mode & 0o077)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path, flags if existing else flags | os.O_CREAT, 0o600)
        try:
            self.identity = os.fstat(fd)
        finally:
            os.close(fd)
        with self._transaction(initialize=not existing):
            pass

    @contextmanager
    def _transaction(self, *, initialize=False, exclusive=False):
        info = self.path.lstat()
        _require(os.path.samestat(self.identity, info) and stat.S_ISREG(info.st_mode)
                 and info.st_nlink == 1 and info.st_uid == os.getuid() and not info.st_mode & 0o077)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            # Leased writers wait for rollback-journal readers before sampling
            # the deadline. In WAL mode readers do not block writer commit.
            db.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if initialize and not app and not version and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APP}")
                app, version = _APP, 1
            if initialize and (app, version) == (_APP, 1):
                for statement in _STEPS:
                    db.execute(statement)
                db.execute("PRAGMA user_version=2")
            else:
                _require((app, version) == (_APP, 2), "conflict")
            yield db

    def register_revision(self, principal, revision, tools):
        scope = _auth(principal)
        with self._transaction() as db:
            return dict(revision=revision, scope=_pin(db, scope, revision, _scope(tools)))

    def revision(self, principal, revision):
        scope = _auth(principal, read=True)
        _require(_matches(revision, _PIN))
        with self._transaction() as db:
            row = db.execute("SELECT scope FROM revisions WHERE tenant=? AND project=? AND pin=?",
                             (*scope, revision)).fetchone()
            _require(row, "denied")
            return dict(revision=revision, scope=json.loads(row["scope"]))

    def submit(self, principal, key, goal, revision, budget):
        _require(type(budget) is int and 1 <= budget <= 100)
        return self._create(principal, key, goal, revision, budget, None, None)

    def delegate(self, principal, parent, key, goal, revision, tools):
        _require(_matches(parent, _ID))
        return self._create(principal, key, goal, revision, None, parent, _scope(tools))

    def _create(self, principal, key, goal, revision, budget, parent, requested):
        scope = _auth(principal)
        _require(_matches(key, _KEY) and _matches(revision, _PIN) and type(goal) is str
                 and goal.strip() and goal.isprintable() and len(goal.encode()) <= 500)
        binding = _request_hash(goal, revision, budget, parent, requested)
        with self._transaction() as db:
            old = db.execute("SELECT * FROM runs WHERE tenant=? AND project=? AND request_key=?",
                             (*scope, key)).fetchone()
            if old:
                _require(old["request_hash"] == binding, "conflict")
                return _summary(db, old)
            run_id = root = uuid4().hex
            depth = 0
            tools = _pin(db, scope, revision)
            if parent:
                row = _run(db, scope, parent, active=True)
                _open_for_work(db, scope, row)
                allowed = json.loads(row["scope"])
                _require("spawn_agent" in allowed, "denied")
                tools = sorted(set(allowed).intersection(requested, tools))
                depth, root, budget = row["depth"] + 1, row["root"], row["budget"]
                count = db.execute("SELECT count(*) FROM runs WHERE tenant=? AND project=? AND root=?",
                                   (*scope, root)).fetchone()[0]
                _require(depth <= MAX_DEPTH and count < MAX_AGENTS, "conflict")
            db.execute("""INSERT INTO runs (tenant,project,run_id,root,parent,depth,revision,
                          request_key,request_hash,scope,budget) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (*scope, run_id, root, parent, depth, revision, key, binding, canonical(tools), budget))
            return _summary(db, _run(db, scope, run_id))

    def inspect(self, principal, run_id):
        scope = _auth(principal, read=True)
        with self._transaction() as db:
            return _summary(db, _run(db, scope, run_id))

    def export(self, principal, run_id):
        result = self.inspect(principal, run_id)
        return result | {"status": "ready" if result["state"] == "completed" else "pending"}

    def suspend(self, principal, run_id):
        scope = _auth(principal)
        with self._transaction() as db:
            row = _run(db, scope, run_id)
            _require(row["state"] != "completed", "conflict")
            tree = _checked_tree(db, row)
            db.execute("""WITH RECURSIVE branch(id) AS (
                            SELECT ? UNION ALL SELECT r.run_id FROM runs r JOIN branch ON r.parent=branch.id
                            WHERE tenant=? AND project=?)
                          UPDATE runs SET state='suspended' WHERE tenant=? AND project=? AND state='active'
                          AND run_id IN (SELECT id FROM branch)""", (run_id, *scope, *scope))
            if tree and tree["admission"].startswith("leased-"):
                _update_lease_hash(db, (*scope, run_id), tree)
            return _summary(db, _run(db, scope, run_id))

    def attempt(self, principal, run_id, key, operation, payload):
        scope = _auth(principal)
        _require(_matches(key, _KEY) and _matches(payload, _PIN) and type(operation) is str)
        with self._transaction() as db:
            row = _run(db, scope, run_id)
            _require(row["state"] != "suspended", "conflict")
            _require(operation != "spawn_agent" and operation in json.loads(row["scope"]), "denied")
            params = (*scope, run_id)
            old = db.execute("""SELECT * FROM attempts WHERE tenant=? AND project=? AND run_id=?
                                AND request_key=?""", (*params, key)).fetchone()
            if old:
                _require((operation, payload) == (old["operation"], old["payload"]), "conflict")
                return dict(attempt_id=old["attempt_id"])
            _open_for_work(db, scope, row)
            if operation == "complete":
                pending = db.execute("""SELECT 1 FROM runs WHERE tenant=? AND project=? AND parent=?
                                        AND state!='completed' UNION ALL SELECT 1 FROM attempts
                                        WHERE tenant=? AND project=? AND run_id=? AND receipt IS NULL""",
                                     params + params).fetchone()
                _require(not pending, "pending")
            attempt_id = uuid4().hex
            db.execute("""INSERT INTO attempts(tenant,project,run_id,attempt_id,request_key,operation,payload)
                          VALUES (?,?,?,?,?,?,?)""", (*params, attempt_id, key, operation, payload))
            return dict(attempt_id=attempt_id)

    def claim(self, principal, run_id, attempt_id, worker):
        scope = _auth(principal)
        _require(_matches(attempt_id, _ID) and _matches(worker, _KEY))
        with self._transaction() as db:
            _run(db, scope, run_id, active=True)
            now = self.clock()
            row = db.execute("""UPDATE attempts SET holder=?, generation=generation+1, expires=?
                                WHERE tenant=? AND project=? AND run_id=? AND attempt_id=?
                                AND receipt IS NULL AND (expires IS NULL OR expires<=?) RETURNING generation""",
                             (worker, now + 30, *scope, run_id, attempt_id, now)).fetchone()
            _require(row, "conflict")
            return row["generation"]

    def publish(self, principal, run_id, attempt_id, worker, generation, receipt):
        """Called only after the trusted manager independently verifies a local result."""
        scope = _auth(principal)
        _require(_matches(attempt_id, _ID) and _matches(worker, _KEY)
                 and type(generation) is int and 0 < generation < 2**63 and _matches(receipt, _PIN))
        with self._transaction() as db:
            row = _run(db, scope, run_id, active=True)
            result = db.execute("""UPDATE attempts SET receipt=? WHERE tenant=? AND project=? AND run_id=?
                                   AND attempt_id=? AND holder=? AND generation=? AND expires>?
                                   AND receipt IS NULL RETURNING operation""",
                                (receipt, *scope, run_id, attempt_id, worker, generation, self.clock())).fetchone()
            _require(result, "conflict")
            if result["operation"] == "complete":
                db.execute("UPDATE runs SET state='completed' WHERE tenant=? AND project=? AND run_id=?",
                           (*scope, run_id))
                row = _run(db, scope, run_id)
            return _summary(db, row)
