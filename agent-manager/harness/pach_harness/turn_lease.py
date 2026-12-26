"""Fenced reservations for local controlled simulations. No worker or model transport."""
from dataclasses import dataclass, field
from math import isfinite
from uuid import uuid4

from .manager import canonical
from .native_identity import Principal
from .run_control import _ID, _matches, _require


@dataclass(frozen=True)
class VerifiedWorker:
    """Returned by the trusted host after fresh run, actor and worker authorization."""
    manager: Principal
    worker_id: str


@dataclass(frozen=True)
class TurnLease:
    run_id: str
    actor: str
    checkpoint: int
    generation: int
    expires: float
    token: str = field(repr=False)


# Additive schema 2 extension. The admission prefix also refuses old
# ControlledSteps writers, which expect a bare configuration digest.
_PREFIX = "leased-v1:"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS turn_leases (
        tenant TEXT NOT NULL, project TEXT NOT NULL, run_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation>0), checkpoint INTEGER NOT NULL,
        actor TEXT NOT NULL, worker TEXT NOT NULL, token TEXT NOT NULL, expires REAL NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('open','expired','cancelled','committed')),
        call_id TEXT, CHECK((state='committed') = (call_id IS NOT NULL)),
        PRIMARY KEY(tenant,project,run_id,generation), UNIQUE(tenant,project,run_id,call_id),
        FOREIGN KEY(tenant,project,run_id) REFERENCES step_trees,
        FOREIGN KEY(tenant,project,run_id,call_id) REFERENCES step_calls
            DEFERRABLE INITIALLY DEFERRED)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_open_turn
       ON turn_leases(tenant,project,run_id) WHERE state='open'""",
    """CREATE TRIGGER IF NOT EXISTS fence_turn BEFORE INSERT ON step_calls
       WHEN EXISTS (SELECT 1 FROM step_trees WHERE tenant=NEW.tenant AND project=NEW.project
                    AND run_id=NEW.run_id AND admission LIKE 'leased-v1:%')
       AND NOT EXISTS (SELECT 1 FROM turn_leases WHERE tenant=NEW.tenant AND project=NEW.project
                       AND run_id=NEW.run_id AND state='committed' AND actor=NEW.actor AND call_id=NEW.call_id)
       BEGIN SELECT RAISE(ABORT,'unfenced turn'); END""",
    """CREATE TRIGGER IF NOT EXISTS suspend_turn AFTER UPDATE OF state ON runs
       WHEN NEW.state='suspended'
       BEGIN UPDATE turn_leases SET state='cancelled' WHERE tenant=NEW.tenant AND project=NEW.project
             AND run_id=NEW.run_id AND state='open'; END""",
    """CREATE TRIGGER IF NOT EXISTS retain_turn BEFORE DELETE ON turn_leases
       BEGIN SELECT RAISE(ABORT,'immutable turn'); END""",
    """CREATE TRIGGER IF NOT EXISTS close_turn_once BEFORE UPDATE ON turn_leases
       WHEN OLD.state!='open' OR NEW.state='open'
         OR (OLD.tenant,OLD.project,OLD.run_id,OLD.generation,OLD.checkpoint,OLD.actor,
             OLD.worker,OLD.token,OLD.expires) IS NOT
            (NEW.tenant,NEW.project,NEW.run_id,NEW.generation,NEW.checkpoint,NEW.actor,
             NEW.worker,NEW.token,NEW.expires)
       BEGIN SELECT RAISE(ABORT,'immutable turn'); END""",
    """CREATE TRIGGER IF NOT EXISTS append_turn BEFORE INSERT ON turn_leases
       WHEN NEW.state!='open' OR EXISTS (SELECT 1 FROM turn_leases WHERE tenant=NEW.tenant
           AND project=NEW.project AND run_id=NEW.run_id AND state='open')
         OR NEW.generation!=1+coalesce(
          (SELECT max(generation) FROM turn_leases WHERE tenant=NEW.tenant AND project=NEW.project
           AND run_id=NEW.run_id),0)
       BEGIN SELECT RAISE(ABORT,'invalid turn generation'); END""",
)


def _install(db):
    for statement in _SCHEMA:
        db.execute(statement)


def _bind_history(db, key, checkpoint, admission, digest):
    """Pin the latest generation and each spent grant to the tree's independent hash."""
    definitions = {row[0] for row in db.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name IN ('turn_leases','step_calls','runs')")}
    _require(admission.startswith(_PREFIX) and
             all(sql.replace(" IF NOT EXISTS", "") in definitions for sql in _SCHEMA), "conflict")
    latest = db.execute("""SELECT * FROM turn_leases WHERE tenant=? AND project=? AND run_id=?
                           ORDER BY generation DESC LIMIT 1""", key).fetchone()
    live = db.execute("""SELECT generation FROM turn_leases WHERE tenant=? AND project=?
                         AND run_id=? AND state='open'""", key).fetchone()
    _require(not live or (live[0] == latest["generation"] and latest["checkpoint"] == checkpoint),
             "conflict")
    digest.update(canonical([admission, tuple(latest) if latest else None]).encode())
    # Index lookups by call ID are bounded by the 100 logical turns, even
    # after repeated abandonment or expiry of unspent reservations.
    rows = db.execute("""SELECT c.actor AS caller,c.seq,l.* FROM step_calls c LEFT JOIN turn_leases l
                         USING(tenant,project,run_id,call_id)
                         WHERE c.tenant=? AND c.project=? AND c.run_id=? ORDER BY c.call_id""", key)
    for row in rows:
        _require(row["state"] == "committed" and row["caller"] == row["actor"] and
                 (row["seq"] is None or row["seq"] == row["checkpoint"] + 1), "conflict")
        digest.update(canonical(tuple(row)).encode())


def _now(service):
    value = service.control.clock()
    _require(type(value) in (int, float) and isfinite(value) and value >= 0, "conflict")
    return value


def _claim(db, service, worker, actor, checkpoint, seconds):
    _require(type(seconds) is int and 1 <= seconds <= 300)
    now = _now(service)
    expires = now + seconds
    _require(isfinite(expires) and now < expires)
    prior = db.execute("""SELECT generation,state,expires FROM turn_leases
                          WHERE tenant=? AND project=? AND run_id=?
                          ORDER BY generation DESC LIMIT 1""", service.key).fetchone()
    if prior and prior["state"] == "open":
        _require(prior["expires"] <= now, "conflict")
        db.execute("""UPDATE turn_leases SET state='expired' WHERE tenant=? AND project=?
                      AND run_id=? AND state='open'""", service.key)
    generation = prior["generation"] + 1 if prior else 1
    token = uuid4().hex
    db.execute("""INSERT INTO turn_leases
                  (tenant,project,run_id,generation,checkpoint,actor,worker,token,expires,state)
                  VALUES (?,?,?,?,?,?,?,?,?,'open')""",
               (*service.key, generation, checkpoint, actor, worker, token, expires))
    return TurnLease(service.run_id, actor, checkpoint, generation, expires, token)


def _authorize(db, service, worker, actor, lease, checkpoint, *, replay=None):
    _require(type(lease) is TurnLease and lease.run_id == service.run_id and lease.actor == actor
             and type(lease.generation) is int and 0 < lease.generation < 2**63
             and type(lease.checkpoint) is int and lease.checkpoint == checkpoint
             and type(lease.expires) in (int, float) and _matches(lease.token, _ID), "conflict")
    row = db.execute("""SELECT * FROM turn_leases WHERE tenant=? AND project=? AND run_id=?
                        AND generation=?""", (*service.key, lease.generation)).fetchone()
    _require(row and (row["worker"], row["actor"], row["checkpoint"], row["token"], row["expires"])
             == (worker, actor, checkpoint, lease.token, lease.expires), "conflict")
    if replay is not None:
        # The winning worker may read its receipt after expiry but cannot
        # use the spent grant for a new operation at the same checkpoint.
        _require(row["state"] == "committed" and row["call_id"] == replay, "conflict")
    else:
        _require(row["state"] == "open" and row["expires"] > _now(service), "conflict")


def _close(db, service, lease, call_id=None):
    state = "cancelled" if call_id is None else "committed"
    changed = db.execute("""UPDATE turn_leases SET state=?,call_id=? WHERE tenant=? AND project=?
                            AND run_id=? AND generation=? AND token=? AND state='open' AND expires>?""",
                         (state, call_id, *service.key, lease.generation, lease.token, _now(service)))
    _require(changed.rowcount == 1, "conflict")
