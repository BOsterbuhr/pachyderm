"""Private run-scoped reservations for child evidence. No native credentials or file bodies."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from .live_pach import _MAX_EVIDENCE, _MAX_REPORT, _REPORT, _evidence_repo
from .manager import canonical
from .native_identity import Principal, _LABEL, _SUBJECT, _valid_principal
from .report_policy import approved_pin, validate_report
from .tree import MAX_AGENTS, MAX_DEPTH


_APP = 0x50414D48  # PAMH
_ID = re.compile("[0-9a-f]{32}")
_SCHEMA = (
    """CREATE TABLE manifest (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT NOT NULL)""",
    """CREATE TABLE reservations (
        owner TEXT PRIMARY KEY NOT NULL, handle_id TEXT UNIQUE NOT NULL,
        repo TEXT UNIQUE NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL) WITHOUT ROWID""",
    """CREATE TABLE receipts (
        handle_id TEXT PRIMARY KEY NOT NULL REFERENCES reservations(handle_id), commit_id TEXT NOT NULL) WITHOUT ROWID""",
    # Reject INSERT OR REPLACE before SQLite can silently delete an earlier charge.
    """CREATE TRIGGER once_manifest BEFORE INSERT ON manifest WHEN EXISTS(SELECT 1 FROM manifest)
        BEGIN SELECT RAISE(ABORT,'existing manifest'); END""",
    """CREATE TRIGGER once_reservation BEFORE INSERT ON reservations WHEN EXISTS(
        SELECT 1 FROM reservations WHERE owner=NEW.owner OR handle_id=NEW.handle_id OR repo=NEW.repo)
        BEGIN SELECT RAISE(ABORT,'existing reservation'); END""",
    """CREATE TRIGGER once_receipt BEFORE INSERT ON receipts WHEN EXISTS(
        SELECT 1 FROM receipts WHERE handle_id=NEW.handle_id)
        BEGIN SELECT RAISE(ABORT,'existing receipt'); END""",
    *(f"""CREATE TRIGGER immutable_{table}_{action} BEFORE {action} ON {table}
           BEGIN SELECT RAISE(ABORT,'immutable handle record'); END"""
      for table in ("manifest", "reservations", "receipts") for action in ("UPDATE", "DELETE")),
)


def _require(ok, error="invalid_handle_ledger"):
    if not ok:
        raise ValueError(error)


def _deny_unless(ok):
    if not ok:
        raise PermissionError("handle_denied")


def _id(value):
    return type(value) is str and _ID.fullmatch(value)


def _bindings(tenant, project, actors):
    _require(type(actors) is dict and "a1" in actors and 1 <= len(actors) <= MAX_AGENTS)
    owners, parents, names = {}, {}, set()
    for actor, entry in actors.items():
        _require(type(actor) is str and re.fullmatch(r"a(?:[1-9]|10)", actor)
                 and type(entry) is tuple and len(entry) == 2)
        robot, parent = entry
        _require(type(robot) is str and _SUBJECT.fullmatch(robot) and robot.startswith("robot:pam-")
                 and _valid_principal(robot) and robot not in names)
        _require(parent is None if actor == "a1" else type(parent) is str and parent in actors)
        role = "manager" if actor == "a1" else "worker"
        owners[actor] = Principal(robot, tenant, project, role, robot)
        parents[actor] = parent
        names.add(robot)
    readers = {}
    for actor in owners:
        current, branch = actor, set()
        while current is not None:
            _require(current not in branch and len(branch) <= MAX_DEPTH)
            branch.add(current)
            current = parents[current]
        readers[actor] = frozenset(branch)
    return owners, readers


class ChildHandles:
    """One trusted manager supplies current authenticated principals and verified bytes."""

    def __init__(self, path, *, tenant, project, run_id, actors, budget, initialize=False):
        self._path = Path(path)
        _require(type(initialize) is bool and self._path.is_absolute() and type(tenant) is str
                 and _LABEL.fullmatch(tenant) and type(project) is str
                 and re.fullmatch("pam-tree-[a-f0-9]{10}", project) and _id(run_id)
                 and type(budget) is int and 1 <= budget <= _MAX_EVIDENCE)
        self._scope = tenant, project, run_id
        self._budget = budget
        self._owners, self._readers = _bindings(tenant, project, actors)
        self._binding = canonical(dict(tenant=tenant, project=project, run_id=run_id,
                                       actors=actors, budget=budget))
        self._private_directory()
        flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
        fd = os.open(self._path, flags | (os.O_CREAT | os.O_EXCL if initialize else 0), 0o600)
        try:
            self._identity = os.fstat(fd)
        finally:
            os.close(fd)
        with self._transaction(initialize=initialize, reopen=not initialize):
            pass

    @property
    def tenant(self):
        return self._scope[0]

    @property
    def project(self):
        return self._scope[1]

    @property
    def run_id(self):
        return self._scope[2]

    def _private_directory(self):
        info = self._path.parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)

    @contextmanager
    def _transaction(self, *, initialize=False, reopen=False):
        self._private_directory()
        info = self._path.lstat()
        _require(os.path.samestat(info, self._identity) and stat.S_ISREG(info.st_mode)
                 and info.st_uid == os.getuid() and info.st_nlink == 1 and not info.st_mode & 0o077)
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if initialize:
                for sql in _SCHEMA:
                    db.execute(sql)
                db.execute(f"PRAGMA application_id={_APP}")
                db.execute("PRAGMA user_version=2")
                db.execute("INSERT INTO manifest VALUES (1,?)", (self._binding,))
            version, = db.execute("PRAGMA user_version").fetchone()
            _require(db.execute("PRAGMA application_id").fetchone() == (_APP,)
                     and (version == 2 or (reopen and version == 1)))
            definitions = {row[0] for row in db.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'")}
            _require(definitions == set(_SCHEMA) and db.execute("PRAGMA foreign_key_check").fetchone() is None
                     and db.execute("SELECT * FROM manifest").fetchall() == [(1, self._binding)])
            records, used = {}, 0
            rows = db.execute("""SELECT owner,handle_id,repo,path,size,sha256,commit_id
                                 FROM reservations LEFT JOIN receipts USING(handle_id)""")
            for owner, handle, repo, path, size, digest, commit in rows:
                _require(owner in self._owners and _id(handle) and repo == _evidence_repo(owner)
                         and path == _REPORT and type(size) is int and 1 <= size <= _MAX_REPORT
                         and type(digest) is str and approved_pin(size, digest)
                         and (commit is None or _id(commit)))
                records[owner] = dict(owner=owner, handle_id=handle, repo=repo, path=path, size=size,
                                      sha256=digest, commit=commit, state="verified" if commit else "pending")
                used += size
            _require(used <= self._budget)
            # Fence v1 writers under the same lock as validation. Never upgrade
            # unsupported evidence or silently adopt a downgrade mid-session.
            if version == 1:
                db.execute("PRAGMA user_version=2")
            yield db, records, used

    def _authorize(self, caller, actor):
        _deny_unless(type(actor) is str and type(caller) is Principal
                     and all(type(v) is str for v in (caller.subject, caller.principal, caller.role,
                                                     caller.project, caller.tenant))
                     and self._owners.get(actor) == caller)

    def reserve(self, caller, actor, content: bytes):
        """Only new=True permits one publication. Uncertain uploads stay charged."""
        self._authorize(caller, actor)
        with self._transaction() as (db, records, used):
            # A retry consumes no additional bytes, even when the run is full.
            remaining = _MAX_REPORT if actor in records else self._budget - used
            size, digest = validate_report(content, remaining=remaining)
            if actor in records:
                prior = records[actor]
                _require((prior["size"], prior["sha256"]) == (size, digest), "report_conflict")
                return dict(prior, new=False)
            handle, repo = uuid4().hex, _evidence_repo(actor)
            db.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?)",
                       (actor, handle, repo, _REPORT, size, digest))
            return dict(owner=actor, repo=repo, path=_REPORT, size=size, sha256=digest,
                        handle_id=handle, commit=None, state="pending", new=True)

    def confirm(self, caller, actor, handle_id, commit: str, verified: bytes):
        """Only the owner may seal a receipt after a trusted, commit-pinned readback."""
        self._authorize(caller, actor)
        with self._transaction() as (db, records, _):
            row = records.get(actor)
            _deny_unless(_id(handle_id) and row and handle_id == row["handle_id"])
            _require(_id(commit) and validate_report(verified) == (row["size"], row["sha256"])
                     and row["commit"] in (None, commit), "receipt_conflict")
            if row["commit"] is None:
                db.execute("INSERT INTO receipts VALUES (?,?)", (handle_id, commit))
            return dict(row, commit=commit, state="verified")

    def resolve(self, caller, actor, handle_id):
        """The actor is the caller, never the target owner."""
        self._authorize(caller, actor)
        with self._transaction() as (_, records, _):
            _deny_unless(_id(handle_id))
            row = next((r for r in records.values() if r["handle_id"] == handle_id), None)
            _deny_unless(row and actor in self._readers[row["owner"]])
            _require(row["state"] == "verified", "upload_unverified")
            return row

    def usage(self):
        """Host-only total, including pending reservations."""
        with self._transaction() as (_, _, used):
            return used
