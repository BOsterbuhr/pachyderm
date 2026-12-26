"""Offline CHG-1842 authorization exercise. No cluster credentials or target client.

The host supplies synthetic identities, current role bindings and any child
relationships before use. Callback and receipt are internal test interfaces.
Neither this database nor a model response confers real authority.
"""
import fcntl
import hashlib
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time
from uuid import uuid4

from .manager import canonical

_MAX_DEPTH = 32
_MAX_TREE = 256


@dataclass(frozen=True, slots=True)
class Principal:
    tenant: str
    issuer: str
    subject: str


@dataclass(frozen=True, slots=True)
class Scale:
    ticket: str = "CHG-1842"
    operation: str = "scale"
    cluster: str = "stage-01"
    namespace: str = "shop"
    deployment: str = "cart"
    uid: str = "U1"
    resource_version: str = "R1"
    previous: int = 3
    replicas: int = 5


def _exact(request):
    return (type(request) is Scale and
            all(type(getattr(request, name)) is type(expected) and getattr(request, name) == expected
                for name, expected in asdict(Scale()).items()))


def _identifier(value):
    if type(value) is not str or not 0 < len(value) <= 128 or not value.isprintable() or not value.strip():
        raise ValueError("Expected a bounded identifier")
    return value


class _WriterBusy(PermissionError):
    pass


class SimulatedGrants:
    """One local file per issuer and tenant. Trust only the host's role map."""

    def __init__(self, path, tenant, issuer, roles: dict[Principal, str], *, clock=time):
        self.path, self.roles, self.clock = path, roles, clock
        self.scope = (_identifier(tenant), _identifier(issuer))
        with self._transaction(initialize=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                run TEXT PRIMARY KEY, suspended INTEGER NOT NULL DEFAULT 0)""")
            # Keep the old effective bit for inspection. Every legacy run was
            # independent, so its existing pause belongs to that run alone.
            columns = tuple(row["name"] for row in db.execute("PRAGMA table_info(runs)"))
            if columns == ("run", "suspended"):
                db.execute("ALTER TABLE runs ADD COLUMN parent TEXT REFERENCES runs(run)")
                db.execute("""ALTER TABLE runs ADD COLUMN local_hold INTEGER NOT NULL
                              DEFAULT 0 CHECK(local_hold IN (0,1))""")
                db.execute("UPDATE runs SET local_hold=suspended")
                columns += ("parent", "local_hold")
            if columns == ("run", "suspended", "parent", "local_hold"):
                db.execute("""ALTER TABLE runs ADD COLUMN hold_id TEXT CHECK(hold_id IS NULL OR
                              (length(hold_id)=32 AND hold_id NOT GLOB '*[^a-f0-9]*'))""")
                db.execute("UPDATE runs SET hold_id=lower(hex(randomblob(16))) WHERE local_hold=1")
            elif columns != ("run", "suspended", "parent", "local_hold", "hold_id"):
                raise PermissionError("Unexpected run schema")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS current_holds ON runs(hold_id)")
            db.execute("""CREATE TRIGGER IF NOT EXISTS consistent_hold BEFORE UPDATE ON runs
                          WHEN NEW.local_hold != (NEW.hold_id IS NOT NULL)
                          BEGIN SELECT RAISE(ABORT,'inconsistent local hold'); END""")
            db.execute("CREATE INDEX IF NOT EXISTS runs_by_parent ON runs(parent)")
            db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_run BEFORE UPDATE OF run,parent
                          ON runs BEGIN SELECT RAISE(ABORT,'immutable run binding'); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS retain_run BEFORE DELETE ON runs
                          BEGIN SELECT RAISE(ABORT,'immutable run binding'); END""")
            # SQLite REPLACE can skip delete triggers on other connections.
            db.execute("""CREATE TRIGGER IF NOT EXISTS no_replace_run BEFORE INSERT ON runs
                          WHEN EXISTS (SELECT 1 FROM runs WHERE run=NEW.run)
                          BEGIN SELECT RAISE(ABORT,'immutable run binding'); END""")
            db.execute("""CREATE TABLE IF NOT EXISTS grants (
                digest TEXT PRIMARY KEY, run TEXT, call TEXT, requester TEXT, request TEXT,
                state TEXT, approver TEXT, expires REAL, writer TEXT, attempt TEXT UNIQUE,
                reply INTEGER, auditor TEXT, receipt INTEGER, ready INTEGER, UNIQUE(run,call))""")
            db.execute("""CREATE TABLE IF NOT EXISTS grant_conflicts (
                attempt TEXT PRIMARY KEY, conflicting_status INTEGER NOT NULL)""")

    @contextmanager
    def _transport_lock(self, mode):
        # SQLite commits the intent before the callback. Keep a separate lock
        # until the reply is durable, without blocking inspection or suspension.
        path = Path(self.path).resolve(strict=True)
        if path.stat().st_nlink != 1:
            raise PermissionError("Expected a private ledger")
        fd = os.open(str(path) + ".writer", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("Expected a private writer lock")
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise _WriterBusy("Dispatch or reconciliation in progress") from exc
            yield
        finally:
            os.close(fd)

    @contextmanager
    def _transaction(self, *, initialize=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if initialize and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                db.execute("""CREATE TABLE authority (
                    id INTEGER PRIMARY KEY CHECK(id=1), tenant TEXT, issuer TEXT)""")
                db.execute("INSERT INTO authority VALUES (1,?,?)", self.scope)
            scope = db.execute("SELECT tenant,issuer FROM authority WHERE id=1").fetchone()
            if scope is None or tuple(scope) != self.scope:
                raise PermissionError("Foreign ledger")
            yield db

    def _check(self, user, role):
        if (type(user) is not Principal or (user.tenant, user.issuer) != self.scope
                or self.roles.get(user) != role):
            raise PermissionError("Unauthorized principal")
        return _identifier(user.subject)

    def _record(self, run, call, actor):
        record = canonical([*self.scope, _identifier(run), _identifier(call), actor, asdict(Scale())])
        return record, hashlib.sha256(record.encode()).hexdigest()

    def _get(self, db, digest, state=None):
        row = db.execute("SELECT * FROM grants WHERE digest=?", (_identifier(digest),)).fetchone()
        if row is None or (state and row["state"] != state):
            raise PermissionError("No matching grant in the required state")
        if (row["request"], digest) != self._record(row["run"], row["call"], row["requester"]):
            raise PermissionError("Stored proposal changed")
        return row

    @staticmethod
    def _lineage(db, run, *, create=False, active=False):
        """Read the run up to its root and verify the materialized holds."""
        _identifier(run)
        if create and not db.execute("SELECT 1 FROM runs WHERE run=?", (run,)).fetchone():
            if db.execute("SELECT 1 FROM grants WHERE run=?", (run,)).fetchone():
                raise PermissionError("Missing grant run")
            db.execute("INSERT INTO runs(run) VALUES (?)", (run,))
        path = []
        while run is not None:
            row = db.execute("SELECT * FROM runs WHERE run=?", (_identifier(run),)).fetchone()
            if row is None or len(path) > _MAX_DEPTH:
                raise PermissionError("Invalid run ancestry")
            path.append(row)
            run = row["parent"]
        held = False
        for row in reversed(path):
            held = held or row["local_hold"]
            if row["local_hold"] != (row["hold_id"] is not None) or row["suspended"] != held:
                raise PermissionError("Inconsistent run suspension")
        if active and held:
            raise PermissionError("Run suspended")
        return path

    @staticmethod
    def _subtree(db, root, depth):
        """Bound both traversal and the SQL parameter count. Parents come first."""
        nodes = [(root, depth)]
        for parent, level in nodes:
            for child in db.execute("SELECT * FROM runs WHERE parent=? LIMIT ?",
                                    (parent["run"], _MAX_TREE + 1 - len(nodes))):
                if level >= _MAX_DEPTH or len(nodes) >= _MAX_TREE:
                    raise PermissionError("Run tree too large")
                if (child["local_hold"] != (child["hold_id"] is not None)
                        or child["suspended"] != (parent["suspended"] or child["local_hold"])):
                    raise PermissionError("Inconsistent run suspension")
                nodes.append((child, level + 1))
        return nodes

    def bind_child(self, user, parent, child):
        """A trusted controller registers a fresh child before any proposal."""
        with self._transaction() as db:
            self._check(user, "controller")
            if _identifier(parent) == _identifier(child):
                raise ValueError("A run cannot parent itself")
            existing = db.execute("SELECT parent FROM runs WHERE run=?", (child,)).fetchone()
            if existing is not None:
                if existing["parent"] != parent:
                    raise PermissionError("Run already bound")
                self._lineage(db, child)
                return
            if db.execute("SELECT 1 FROM grants WHERE run=?", (child,)).fetchone():
                raise PermissionError("Run already used")
            path = self._lineage(db, parent, create=True, active=True)
            if len(path) > _MAX_DEPTH or len(self._subtree(db, path[-1], 0)) >= _MAX_TREE:
                raise PermissionError("Run tree too large")
            db.execute("INSERT INTO runs(run,parent) VALUES (?,?)", (child, parent))

    def propose(self, user, run, call, request: Scale):
        if not _exact(request):
            raise ValueError("Only the exact staging fixture is supported")
        with self._transaction() as db:
            actor = self._check(user, "requester")
            record, digest = self._record(run, call, actor)
            self._lineage(db, run, create=True, active=True)
            db.execute("""INSERT OR IGNORE INTO grants(digest,run,call,requester,request,state)
                          VALUES (?,?,?,?,?,'pending')""", (digest, run, call, actor, record))
            self._get(db, digest)  # A retry cannot change the requester or revive an old grant.
            return digest

    def approve(self, user, digest):
        with self._transaction() as db:
            actor = self._check(user, "approver")
            row = self._get(db, digest, "pending")
            self._lineage(db, row["run"], active=True)
            if actor == row["requester"]:
                raise PermissionError("Independent review required")
            db.execute("UPDATE grants SET approver=?, expires=?, state='approved' WHERE digest=?",
                       (actor, self.clock() + 300, digest))

    def local_hold(self, user, run):
        """Return this known run's local pause ID, excluding inherited holds."""
        with self._transaction() as db:
            self._check(user, "controller")
            return self._lineage(db, run)[0]["hold_id"]

    def suspend(self, user, run, suspended=True, *, expected_hold=None):
        """Set one local hold, fence unused subtree grants and report unknown attempts."""
        if type(suspended) is not bool:
            raise ValueError("Expected boolean")
        if suspended and expected_hold is not None:
            raise ValueError("Only a release can specify an expected hold")
        with self._transaction() as db:
            self._check(user, "controller")
            path = self._lineage(db, run, create=True)
            nodes = self._subtree(db, path[0], len(path) - 1)
            hold = path[0]["hold_id"]
            if suspended:
                hold = hold or uuid4().hex
            else:
                # The legacy unconditional release is only for isolated runs.
                # An old release must never clear a later pause of a linked run.
                linked = len(path) > 1 or len(nodes) > 1
                if ((linked or expected_hold is not None)
                        and (type(expected_hold) is not str or expected_hold != hold)):
                    raise PermissionError("No matching local hold")
                hold = None
            held = {run: suspended or (len(path) > 1 and path[1]["suspended"])}
            for row, _ in nodes[1:]:
                held[row["run"]] = held[row["parent"]] or row["local_hold"]
            db.execute("UPDATE runs SET local_hold=?,hold_id=? WHERE run=?", (suspended, hold, run))
            db.executemany("UPDATE runs SET suspended=? WHERE run=?",
                           ((value, key) for key, value in held.items()))
            subtree = ",".join("?" for _ in held)
            if suspended:
                db.execute(f"""UPDATE grants SET state='revoked' WHERE run IN ({subtree})
                               AND state IN ('pending','approved')""", tuple(held))
            return [row[0] for row in db.execute(
                f"SELECT attempt FROM grants WHERE run IN ({subtree}) AND state='unknown'", tuple(held))]

    def dispatch(self, user, digest, submitted: Scale, simulate):
        """Consume before simulate(attempt, Scale()). Its reply is only a claim."""
        with self._transport_lock(fcntl.LOCK_EX):
            return self._dispatch(user, digest, submitted, simulate)

    def _dispatch(self, user, digest, submitted, simulate):
        with self._transaction() as db:
            writer = self._check(user, "writer")
            row = self._get(db, digest, "approved")
            self._lineage(db, row["run"], active=True)
            if writer in (row["requester"], row["approver"]):
                raise PermissionError("Separate writer required")
            valid = (_exact(submitted) and self.clock() < row["expires"]
                     and self.roles.get(Principal(*self.scope, row["requester"])) == "requester"
                     and self.roles.get(Principal(*self.scope, row["approver"])) == "approver")
            if not valid:
                db.execute("UPDATE grants SET state='revoked' WHERE digest=?", (digest,))
            else:
                # The entire ledger models one ticket and one conditional target version.
                if db.execute("""SELECT 1 FROM grants WHERE state IN ('unknown','applied')
                                 UNION ALL SELECT 1 FROM grant_conflicts LIMIT 1""").fetchone():
                    raise PermissionError("Prior attempt unresolved or already applied")
                attempt = uuid4().hex
                db.execute("UPDATE grants SET state='unknown',writer=?,attempt=? WHERE digest=?",
                           (writer, attempt, digest))
        if not valid:
            raise PermissionError("Request or current authority changed")
        try:
            reply = simulate(attempt, Scale())
        except Exception:
            return attempt  # Lost reply. Preserve uncertainty and never dispatch again.
        if type(reply) is int and 100 <= reply <= 599:
            with self._transaction() as db:
                db.execute("UPDATE grants SET reply=? WHERE attempt=?", (reply, attempt))
        return attempt

    def observe(self, user, digest, attempt, request: Scale, status: int, ready: bool):
        """Only matched simulated response-stage evidence resolves an unknown intent."""
        self._observe(user, digest, attempt, request, status, ready, settled=False)

    def observe_settled(self, user, digest, attempt, request: Scale, status: int) -> bool:
        """Commit a verified response only after the writer releases the ledger."""
        try:
            with self._transport_lock(fcntl.LOCK_SH):
                return self._observe(user, digest, attempt, request, status, False, settled=True)
        except _WriterBusy:
            return False

    def _observe(self, user, digest, attempt, request, status, ready, *, settled):
        with self._transaction() as db:
            auditor = self._check(user, "auditor")
            row = self._get(db, digest)
            if (auditor in (row["requester"], row["approver"], row["writer"])
                    or row["attempt"] != _identifier(attempt) or not _exact(request)
                    or type(status) is not int or status not in (200, 409, 429)
                    or type(ready) is not bool):
                raise ValueError("Unmatched or ambiguous evidence")
            if settled:
                if row["receipt"] not in (None, status):
                    # Preserve the original receipt. A conflicting signed result
                    # permanently fences this single-ticket fixture, even on replay.
                    db.execute("INSERT OR IGNORE INTO grant_conflicts VALUES (?,?)", (attempt, status))
                    return False
                if (row["reply"] not in (None, status)
                        or db.execute("SELECT 1 FROM grant_conflicts WHERE attempt=?", (attempt,)).fetchone()):
                    return False
            if row["receipt"] is not None:
                if row["receipt"] != status:
                    raise ValueError("Conflicting receipt")
                return True
            # This fixture models one conditional target version. An earlier
            # approval cannot silently become a retry when a rejection arrives.
            db.execute("UPDATE grants SET state='revoked' WHERE state IN ('pending','approved')")
            db.execute("""UPDATE grants SET state=?,auditor=?,receipt=?,ready=? WHERE digest=?""",
                       ("applied" if status == 200 else "rejected", auditor, status, ready, digest))
            return True

    def inspect(self, user, digest):
        with self._transaction() as db:
            self._check(user, "auditor")
            row = dict(self._get(db, digest))
            conflict = db.execute("SELECT conflicting_status FROM grant_conflicts WHERE attempt=?",
                                  (row["attempt"],)).fetchone()
            if conflict:
                row["conflicting_status"] = conflict[0]
            return row
