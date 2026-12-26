"""One Manager v1 simulation inside an existing companion run.

Only pure local tree operations are allowed here. A single SQLite writer
transaction commits the tree, receipt and any leased turn together.
Never run a model, native tool or other external effect under this lock.
"""
from datetime import UTC, datetime
from hashlib import sha256
import json

from . import turn_lease
from .envelopes import host_step
from .host_adapter import _request
from .manager import canonical
from .native_identity import Principal
from .run_control import (RunControl, _KEY, _checked_tree, _matches, _record_hash,
                          _request_hash, _require, _run, _summary, _update_lease_hash)
from .tree import AgentTree


def _digest(value):
    return sha256(canonical(value).encode()).hexdigest()


class ControlledSteps:
    """Bind an operator-provided admission to exactly one existing root."""

    def __init__(self, path, run_id, revision, cfg, *, create, leased=False):
        _require(type(leased) is bool)
        self.leased = leased
        self.control = RunControl(path, existing=True)
        self.scope = cfg["tenant"], cfg["project"]
        self.run_id = run_id
        self.key = *self.scope, run_id
        self.actors = dict(cfg["actors"])
        self.manager = Principal(_digest(cfg), *self.scope, "manager", "robot:tool-host")
        with self.control._transaction() as db:
            row = _run(db, self.scope, run_id)
            _require(row["root"] == run_id and row["parent"] is None and row["revision"] == revision
                     and row["request_key"] == cfg["key"] and row["budget"] == cfg["budget"]
                     and row["request_hash"] == _request_hash(cfg["goal"], revision, cfg["budget"]))
            if create:
                _require(row["state"] == "active" and _summary(db, row)["remaining"] == row["budget"])
                if leased:
                    turn_lease._install(db)
                initial = canonical(AgentTree.initial(cfg["goal"]))
                db.execute("""INSERT INTO step_trees(tenant,project,run_id,admission,state,record_hash)
                              VALUES (?,?,?,?,?,?)""",
                           (*self.key, self._admission(), initial,
                            _record_hash(db, self.key, 0, initial, self._admission())))
            self._tree(db)

    def _admission(self):
        return (turn_lease._PREFIX if self.leased else "") + self.manager.subject

    def _tree(self, db):
        tree = _checked_tree(db, _run(db, self.scope, self.run_id))
        _require(tree and tree["admission"] == self._admission(), "conflict")
        return tree

    def _worker(self, actor, verify):
        if actor not in self.actors:
            raise PermissionError("denied")
        identity = verify(self.run_id, actor)
        if self.leased:
            if (type(identity) is not turn_lease.VerifiedWorker or type(identity.manager) is not Principal
                    or identity.manager != self.manager
                    or not _matches(identity.worker_id, _KEY)):
                raise PermissionError("denied")
            return identity.worker_id
        if identity != self.manager:
            raise PermissionError("denied")
        return None

    def claim(self, actor, verify, checkpoint, *, seconds=30):
        """Reserve one simulation turn. Only the trusted verifier supplies the worker identity."""
        _require(self.leased and type(checkpoint) is int and checkpoint >= 0)
        with self.control._transaction(exclusive=True) as db:
            worker = self._worker(actor, verify)
            row = _run(db, self.scope, self.run_id, active=True)
            tree = self._tree(db)
            _require(tree["checkpoint"] == checkpoint, "conflict")
            context = AgentTree.turn_context(json.loads(tree["state"]), _summary(db, row)["remaining"])
            _require(context and context["remaining"] > 0, "conflict")
            if actor != context["agent"]["id"]:
                raise PermissionError("denied")
            lease = turn_lease._claim(db, self, worker, actor, checkpoint, seconds)
            _update_lease_hash(db, self.key, tree)
            _require(lease.expires > turn_lease._now(self), "conflict")
            return lease

    def cancel(self, lease, verify):
        """Abandon an unused reservation. Branch cancellation remains a cancel_agent turn."""
        _require(self.leased and type(lease) is turn_lease.TurnLease)
        with self.control._transaction(exclusive=True) as db:
            worker = self._worker(lease.actor, verify)
            _run(db, self.scope, self.run_id, active=True)
            tree = self._tree(db)
            turn_lease._authorize(db, self, worker, lease.actor, lease, tree["checkpoint"])
            turn_lease._close(db, self, lease)
            _update_lease_hash(db, self.key, tree)
            _require(lease.expires > turn_lease._now(self), "conflict")

    def step(self, actor, verify, raw, delivery_id, *, lease=None):
        with self.control._transaction(exclusive=self.leased) as db:
            # Recheck the certificate after acquiring the same lock as suspend.
            worker = self._worker(actor, verify)
            _require(self.leased == (lease is not None), "conflict")
            row = _run(db, self.scope, self.run_id)
            if row["state"] == "suspended":
                raise PermissionError("denied")
            turn = _Turn(db, self, row, actor, delivery_id, worker, lease)
            try:
                # Validate the complete response before committing any changes.
                reply = host_step(turn, raw, delivery_id=delivery_id)
            except _Rejected:
                reply = None  # Commit a known rejection once without advancing the tree.
            if turn.consumed:
                _require(lease.expires > turn_lease._now(self), "conflict")
            if reply is not None:
                return reply
        raise ValueError("tool_rejected")


class _Rejected(ValueError):
    pass


class _Turn:
    """Transaction-local implementation of the host_step adapter contract."""

    def __init__(self, db, service, row, actor, delivery_id, worker, lease):
        self.db, self.service, self.row = db, service, row
        self.run_id, self.actor, self.delivery_id = service.run_id, actor, delivery_id
        self.worker, self.lease, self.consumed = worker, lease, False

    def call_tool(self, request, *, version, checkpoint, call_id):
        key = *self.service.key, call_id
        at = datetime.now(UTC).isoformat()
        tree = self.service._tree(self.db)
        if request["name"] not in json.loads(self.row["scope"]):
            raise PermissionError("denied")
        digest = _digest([version, checkpoint, request])
        prior = self.db.execute("""SELECT actor,request_hash,receipt FROM step_calls
                                   WHERE tenant=? AND project=? AND run_id=? AND call_id=?""", key).fetchone()
        if self.service.leased:
            turn_lease._authorize(self.db, self.service, self.worker, self.actor, self.lease,
                                  checkpoint, replay=call_id if prior else None)
        if prior:
            if prior["actor"] != self.actor:
                raise PermissionError("denied")
            if self.service.leased and not any(
                    node["id"] == self.actor and node["status"] not in ("cancelled", "failed")
                    for node in json.loads(tree["state"])["agents"]):
                raise PermissionError("denied")
            _require(prior["request_hash"] == digest, "conflict")
            receipt = prior["receipt"]
        else:
            _require(self.row["state"] == "active" and checkpoint == tree["checkpoint"], "conflict")
            state = json.loads(tree["state"])
            remaining = _summary(self.db, self.row)["remaining"]
            context = AgentTree.turn_context(state, remaining)
            if not context or context["agent"]["id"] != self.actor:
                raise PermissionError("denied")
            _require(context["remaining"] > 0, "conflict")
            call = _request(request, context["tools"])
            if call["tool"] == "spawn_agent" and f'a{len(state["agents"]) + 1}' not in self.service.actors:
                raise PermissionError("denied")
            try:
                result, event = AgentTree.simulate(state, call)
            except ValueError:
                # The working copy may have changed. Discard it on rejection.
                receipt = event = seq = None
            else:
                seq = checkpoint + 1
                event = canonical(event)
                receipt = canonical(dict(version=version, checkpoint=seq, call_id=call_id, result=result))
                if all(a["status"] == "completed" for a in state["agents"]):
                    self.db.execute("""UPDATE runs SET state='completed'
                                       WHERE tenant=? AND project=? AND run_id=?""", self.service.key)
            if self.service.leased:
                turn_lease._close(self.db, self.service, self.lease, call_id)
                self.consumed = True
            self.db.execute("""INSERT INTO step_calls
                               (tenant,project,run_id,call_id,actor,request_hash,receipt,event,seq,at)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            (*key, self.actor, digest, receipt, event, seq, at))
            current = seq if seq is not None else checkpoint
            saved = canonical(state) if seq is not None else tree["state"]
            record_hash = _record_hash(self.db, self.service.key, current, saved, tree["admission"])
            self.db.execute("""UPDATE step_trees SET checkpoint=?,state=?,record_hash=?
                               WHERE tenant=? AND project=? AND run_id=?""",
                            (current, saved, record_hash, *self.service.key))
        self.db.execute("""INSERT INTO step_deliveries(tenant,project,run_id,call_id,delivery_id,at)
                           VALUES (?,?,?,?,?,?)""", (*key, self.delivery_id, at))
        if receipt is None:
            raise _Rejected
        return json.loads(receipt)
