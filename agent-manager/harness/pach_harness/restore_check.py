"""B30 offline rehearsal. Only generated fixtures, with no option to activate a restore."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .dispatch_store import DispatchStore
from .grants import Principal, Scale, SimulatedGrants
from .journal import Journal
from .store import Store
from .tree import AgentTree


_DOMAINS = ("grants", "dispatch", "queue", "calls")
_SCOPE = ("pilot", "offline-issuer")


@dataclass(frozen=True)
class _Witness:
    """Held outside both backup sets by the rehearsal controller."""
    run: str
    revoked: str
    consumed: str
    attempt: str
    ledger: str
    reservation: str
    delivery: str
    fingerprints: tuple[str, ...]


class RestoreRejected(ValueError):
    def __init__(self, domains):
        self.domains = tuple(domains)
        super().__init__("Restore blocked by " + ", ".join(self.domains))


@contextmanager
def _read(directory, domain):
    # Never instantiate a writable store for recovery. Opening a pinned dispatch
    # ledger that way would advance its writer generation.
    path = directory / f"{domain}.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise RestoreRejected([domain])
        yield db


def _copy_set(source, destination):
    """SQLite online backup, with callers keeping all fixture writers quiescent."""
    destination.mkdir(mode=0o700)
    for domain in _DOMAINS:
        with _read(source, domain) as src, closing(
                sqlite3.connect(destination / f"{domain}.sqlite")) as dst:
            src.backup(dst)


def _fingerprint(db):
    # Include logical contents and schema, independent of backup file page headers.
    digest = hashlib.sha256()
    for pragma in ("PRAGMA application_id", "PRAGMA user_version"):
        digest.update(str(db.execute(pragma).fetchone()).encode())
    for statement in db.iterdump():
        digest.update(statement.encode() + b"\n")
    return digest.hexdigest()


def _matches(db, domain, w):
    """Verify the particular acknowledged actions, including identity at each position."""
    def rows(sql):
        return db.execute(sql).fetchall()

    if domain == "grants":
        return (rows("SELECT tenant,issuer FROM authority") == [_SCOPE]
                and rows("SELECT run,suspended FROM runs") == [(w.run, 1)]
                and rows("SELECT run,digest,state,attempt FROM grants ORDER BY state") == [
                    (w.run, w.revoked, "revoked", None), (w.run, w.consumed, "unknown", w.attempt)])
    if domain == "dispatch":
        return (rows("SELECT ledger_id,generation FROM dispatch_ledger") == [(w.ledger, 2)]
                and rows("SELECT seq,state FROM dispatch_events ORDER BY seq") == [
                    (1, "bound"), (2, "reserved"), (3, "released"), (4, "claimed")]
                and rows("""SELECT tenant,reservation_id,delivery_id FROM dispatch_claims
                             JOIN dispatch_outbox USING(tenant,dispatch_id)
                             JOIN reservations USING(tenant,dispatch_id)""") == [
                                 (_SCOPE[0], w.reservation, w.delivery)]
                and not rows("SELECT 1 FROM dispatch_completions"))
    if domain == "queue":
        records = rows("SELECT run_id,version,turn_generation,state FROM runs")
        return (len(records) == 1 and records[0][:3] == (w.run, 2, 2)
                and [(a["id"], a["status"]) for a in json.loads(records[0][3])["agents"]]
                == [("a1", "cancelled"), ("a2", "cancelled")]
                and not rows("SELECT 1 FROM tree_leases"))
    return rows("SELECT tenant,run_id,call_id,seq,status FROM call_events ORDER BY seq") == [
        (_SCOPE[0], w.run, w.attempt, 1, "intent"), (_SCOPE[0], w.run, w.attempt, 2, "unknown")]


def _verify(directory, witness):
    if (type(witness) is not _Witness or type(witness.fingerprints) is not tuple
            or len(witness.fingerprints) != len(_DOMAINS)):
        raise RestoreRejected(["independent watermarks"])
    failed = []
    for domain, expected in zip(_DOMAINS, witness.fingerprints, strict=True):
        try:
            with _read(directory, domain) as db:
                if not _matches(db, domain, witness) or _fingerprint(db) != expected:
                    failed.append(domain)
        except (sqlite3.Error, RestoreRejected, ValueError, KeyError, TypeError):
            failed.append(domain)
    if failed:
        raise RestoreRejected(failed)


def _prepare(source, backups):
    """The controller observes acknowledgments and keeps its own post-backup witness."""
    identities = {role: Principal(*_SCOPE, role) for role in
                  ("requester", "approver", "writer", "controller", "auditor")}
    grants = SimulatedGrants(source / "grants.sqlite", *_SCOPE,
                             {p: role for role, p in identities.items()}, clock=lambda: 1000)
    ledger = uuid4().hex
    binding = dict(schema=1, tenant=_SCOPE[0], project="offline-pilot",
                   dispatch_id=uuid4().hex, attempt_id=uuid4().hex, input_commit="1" * 32,
                   spec_commit="2" * 32, packet_sha256="3" * 64)
    with closing(Store(source / "queue.sqlite")) as store, closing(
            Journal(source / "calls.sqlite")) as calls:
        tree = AgentTree.create(store, "Synthetic review", "fixture")
        tree.apply(0, dict(tool="spawn_agent", reason="Queue the check",
                           args=dict(name="Reviewer", task="Review the fixture")))
        run = tree.run_id
        if not store.acquire(run, 1):
            raise RuntimeError("Fixture failed to reserve a turn")
        revoked, consumed = [grants.propose(identities["requester"], run, key, Scale())
                             for key in ("revoke", "consume")]
        for digest in (revoked, consumed):
            grants.approve(identities["approver"], digest)
        path = source / "dispatch.sqlite"
        with closing(DispatchStore(path, ledger_id=ledger, initialize=True)) as dispatch:
            dispatch.bind(binding)
            receipt = dispatch.register(binding)
            reservation = receipt["reservation_id"]
            delivery = dispatch.release(binding, receipt)["delivery_id"]

        _copy_set(source, backups / "before")

        def lost_reply():
            raise TimeoutError("Synthetic lost response")

        def simulate(attempt, _request):
            return calls.invoke(_SCOPE[0], run, "fixture", attempt, "simulate", {}, lost_reply)

        attempt = grants.dispatch(identities["writer"], consumed, Scale(), simulate)
        pending = grants.suspend(identities["controller"], run)
        if pending != [attempt] or grants.inspect(identities["auditor"], revoked)["state"] != "revoked":
            raise RuntimeError("Fixture failed to revoke outstanding authority")
        if not tree.cancel():
            raise RuntimeError("Fixture failed to cancel the queued branch")
        with closing(DispatchStore(path, ledger_id=ledger)) as dispatch:
            claim = dispatch.claim(binding, reservation, delivery)
            if claim != {"claimed": True, "delivery_id": delivery}:
                raise RuntimeError("Fixture failed to consume the delivery")

    fingerprints = []
    for domain in _DOMAINS:
        with _read(source, domain) as db:
            fingerprints.append(_fingerprint(db))
    witness = _Witness(run, revoked, consumed, attempt, ledger, reservation, delivery,
                       tuple(fingerprints))
    _copy_set(source, backups / "after")
    return witness


def rehearse():
    with TemporaryDirectory() as src, TemporaryDirectory() as backups, TemporaryDirectory() as restore:
        witness = _prepare(Path(src), Path(backups))
        for name in ("before", "after"):
            _copy_set(Path(backups) / name, Path(restore) / name)
        try:
            _verify(Path(restore) / "before", witness)
        except RestoreRejected as rejected:
            if rejected.domains != _DOMAINS:
                raise
        else:
            raise RuntimeError("Stale restore passed")
        _verify(Path(restore) / "after", witness)
    return {"scope": "synthetic SQLite only", "decision": "HOLD", "staging_enabled": False,
            "stale_restore": "rejected", "stale_domains": list(_DOMAINS),
            "current_restore": "verified_read_only", "revoked_grants": 1, "consumed_claims": 1,
            "cancelled_agents": 2, "unknown_attempts": 1, "external_writes": 0}


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(json.dumps(rehearse(), sort_keys=True))
