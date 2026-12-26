"""Offline CHG-1842 authorization exercise. No cluster credentials or target client.

The host supplies synthetic identities, current role bindings and a common root
run ID for all descendants. Callback and receipt are internal test interfaces.
Neither this database nor a model response confers real authority.
"""
import hashlib
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from time import time
from uuid import uuid4

from .manager import canonical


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


class SimulatedGrants:
    """One local file per issuer and tenant. Trust only the host's role map."""

    def __init__(self, path, tenant, issuer, roles: dict[Principal, str], *, clock=time):
        self.path, self.roles, self.clock = path, roles, clock
        self.scope = (_identifier(tenant), _identifier(issuer))
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS authority (
                id INTEGER PRIMARY KEY CHECK(id=1), tenant TEXT, issuer TEXT)""")
            db.execute("INSERT OR IGNORE INTO authority VALUES (1,?,?)", self.scope)
            if tuple(db.execute("SELECT tenant,issuer FROM authority").fetchone()) != self.scope:
                raise PermissionError("Foreign ledger")
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                run TEXT PRIMARY KEY, suspended INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS grants (
                digest TEXT PRIMARY KEY, run TEXT, call TEXT, requester TEXT, request TEXT,
                state TEXT, approver TEXT, expires REAL, writer TEXT, attempt TEXT UNIQUE,
                reply INTEGER, auditor TEXT, receipt INTEGER, ready INTEGER, UNIQUE(run,call))""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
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

    def propose(self, user, run, call, request: Scale):
        if not _exact(request):
            raise ValueError("Only the exact staging fixture is supported")
        with self._transaction() as db:
            actor = self._check(user, "requester")
            record, digest = self._record(run, call, actor)
            db.execute("INSERT OR IGNORE INTO runs(run) VALUES (?)", (run,))
            if db.execute("SELECT suspended FROM runs WHERE run=?", (run,)).fetchone()[0]:
                raise PermissionError("Run suspended")
            db.execute("""INSERT OR IGNORE INTO grants(digest,run,call,requester,request,state)
                          VALUES (?,?,?,?,?,'pending')""", (digest, run, call, actor, record))
            self._get(db, digest)  # A retry cannot change the requester or revive an old grant.
            return digest

    def approve(self, user, digest):
        with self._transaction() as db:
            actor = self._check(user, "approver")
            row = self._get(db, digest, "pending")
            if actor == row["requester"]:
                raise PermissionError("Independent review required")
            db.execute("UPDATE grants SET approver=?, expires=?, state='approved' WHERE digest=?",
                       (actor, self.clock() + 300, digest))

    def suspend(self, user, run, suspended=True):
        """Fence all unused grants on this root run. Report any in-flight attempts."""
        if type(suspended) is not bool:
            raise ValueError("Expected boolean")
        with self._transaction() as db:
            self._check(user, "controller")
            db.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (_identifier(run), suspended))
            if suspended:
                db.execute("""UPDATE grants SET state='revoked' WHERE run=?
                              AND state IN ('pending','approved')""", (run,))
            return [row[0] for row in db.execute(
                "SELECT attempt FROM grants WHERE run=? AND state='unknown'", (run,))]

    def dispatch(self, user, digest, submitted: Scale, simulate):
        """Consume before simulate(attempt, Scale()). Its reply is only a claim."""
        with self._transaction() as db:
            writer = self._check(user, "writer")
            row = self._get(db, digest, "approved")
            if writer in (row["requester"], row["approver"]):
                raise PermissionError("Separate writer required")
            valid = (_exact(submitted) and self.clock() < row["expires"]
                     and self.roles.get(Principal(*self.scope, row["requester"])) == "requester"
                     and self.roles.get(Principal(*self.scope, row["approver"])) == "approver")
            if not valid:
                db.execute("UPDATE grants SET state='revoked' WHERE digest=?", (digest,))
            else:
                # The entire ledger models one ticket and one conditional target version.
                if db.execute("SELECT 1 FROM grants WHERE state IN ('unknown','applied')").fetchone():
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
        with self._transaction() as db:
            auditor = self._check(user, "auditor")
            row = self._get(db, digest)
            if (auditor in (row["requester"], row["approver"], row["writer"])
                    or row["attempt"] != _identifier(attempt) or not _exact(request)
                    or type(status) is not int or status not in (200, 409, 429)
                    or type(ready) is not bool):
                raise ValueError("Unmatched or ambiguous evidence")
            if row["receipt"] is not None:
                if row["receipt"] != status:
                    raise ValueError("Conflicting receipt")
                return
            db.execute("""UPDATE grants SET state=?,auditor=?,receipt=?,ready=? WHERE digest=?""",
                       ("applied" if status == 200 else "rejected", auditor, status, ready, digest))

    def inspect(self, user, digest):
        with self._transaction() as db:
            self._check(user, "auditor")
            return dict(self._get(db, digest))
