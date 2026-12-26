"""Private, single-run event ledger. Only the trusted host opens or reports it."""

from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat

from . import envelopes
from .event_ingest import EventIngest


_APP = 0x50414D45  # PAME
_SCHEMA = (
    """CREATE TABLE manifest (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), canonical BLOB NOT NULL)""",
    f"""CREATE TABLE deliveries (
        ordinal INTEGER PRIMARY KEY AUTOINCREMENT CHECK(ordinal BETWEEN 1 AND 210),
        step_id TEXT NOT NULL UNIQUE, raw BLOB NOT NULL CHECK(length(raw) BETWEEN 1 AND {envelopes._LIMIT}),
        wire_digest BLOB NOT NULL CHECK(length(wire_digest)=32))""",
    # SQLite REPLACE can remove a conflicting row without firing DELETE
    # triggers. Refuse replacement before SQLite resolves that conflict.
    """CREATE TRIGGER one_manifest BEFORE INSERT ON manifest WHEN EXISTS(SELECT 1 FROM manifest)
        BEGIN SELECT RAISE(ABORT,'immutable manifest'); END""",
    """CREATE TRIGGER no_replacement BEFORE INSERT ON deliveries WHEN EXISTS(
        SELECT 1 FROM deliveries WHERE step_id=NEW.step_id OR ordinal=NEW.ordinal)
        BEGIN SELECT RAISE(ABORT,'duplicate delivery'); END""",
    *(f"""CREATE TRIGGER immutable_{name}_{action} BEFORE {action} ON {name}
           BEGIN SELECT RAISE(ABORT,'immutable event ledger'); END"""
      for name in ("manifest", "deliveries") for action in ("UPDATE", "DELETE")),
)


def _require(ok):
    if not ok:
        raise ValueError("invalid_event_ledger")


class EventLedger:
    """Supply the same independently retained assignments on every open."""

    def __init__(self, path, *, tenant, project, run_id, expected, assignments, authenticate,
                 initialize=False):
        self._path = Path(path)
        _require(type(initialize) is bool and self._path.is_absolute())
        scope = dict(tenant=tenant, project=project, run_id=run_id, expected=expected)
        EventIngest(**scope, assignments=assignments, authenticate=authenticate)
        pinned = tuple(replace(a, producer=replace(a.producer)) for a in assignments)
        self._manifest = envelopes._dump(dict(scope, schema=1, assignments=[asdict(a) for a in pinned]))
        self._options = dict(scope, assignments=pinned)
        self._owners = {a.step_id: a.producer for a in pinned}
        self._authenticate = authenticate

        self._directory()
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if initialize:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(self._path, flags, 0o600)
        try:
            self._identity = os.fstat(fd)
        finally:
            os.close(fd)
        with self._transaction(write=initialize) as db:
            if initialize:
                db.execute(f"PRAGMA application_id={_APP}")
                db.execute("PRAGMA user_version=1")
                for definition in _SCHEMA:
                    db.execute(definition)
                db.execute("INSERT INTO manifest VALUES (1,?)", (self._manifest,))
            self._replay(db)

    def _directory(self):
        directory = self._path.parent.lstat()
        _require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
                 and not directory.st_mode & 0o077)

    @contextmanager
    def _transaction(self, *, write=False):
        self._directory()
        file = self._path.lstat()
        _require(os.path.samestat(file, self._identity) and stat.S_ISREG(file.st_mode)
                 and file.st_uid == os.getuid() and file.st_nlink == 1 and not file.st_mode & 0o077)
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _replay(self, db):
        _require(db.execute("PRAGMA application_id").fetchone() == (_APP,)
                 and db.execute("PRAGMA user_version").fetchone() == (1,))
        definitions = {sql for sql, in db.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'")}
        _require(definitions == set(_SCHEMA))
        _require(db.execute("SELECT singleton,canonical FROM manifest").fetchall() == [(1, self._manifest)])

        # Historical rows have already passed the live producer check. Replay
        # only against the host's own manifest, never a persisted credential.
        stream = EventIngest(**self._options, authenticate=lambda _, **scope: self._owners[scope["step_id"]])
        count = 0
        for ordinal, step, raw, digest in db.execute(
                "SELECT ordinal,step_id,raw,wire_digest FROM deliveries ORDER BY ordinal"):
            count += 1
            _require(ordinal == count and type(raw) is bytes and sha256(raw).digest() == digest)
            _require(stream.ingest(None, step, raw))
        high = db.execute("SELECT seq FROM sqlite_sequence WHERE name='deliveries'").fetchall()
        _require(high == ([(count,)] if count else []))
        return stream

    def ingest(self, credential, step_id, raw):
        # Validate every arrival, including cached retries, before taking a
        # write lock. No credentials or authentication results enter SQLite.
        current = EventIngest(**self._options, authenticate=self._authenticate)
        current.ingest(credential, step_id, raw)
        with self._transaction(write=True) as db:
            if not self._replay(db).ingest(None, step_id, raw):
                return False
            db.execute("INSERT INTO deliveries(step_id,raw,wire_digest) VALUES (?,?,?)",
                       (step_id, raw, sha256(raw).digest()))
            return True

    def report(self):
        with self._transaction() as db:
            return self._replay(db).report()
