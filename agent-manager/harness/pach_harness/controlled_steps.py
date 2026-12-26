"""One Manager v1 simulation inside an existing companion run.

Only pure local tree operations are allowed here. A single SQLite writer
transaction replaces the separate tree lease and remote-intent journal.
Never run a model, native tool or other external effect under this lock.
"""
from datetime import UTC, datetime
from hashlib import sha256
import json

from .envelopes import host_step
from .host_adapter import _request
from .manager import canonical
from .native_identity import Principal
from .run_control import RunControl, _checked_tree, _record_hash, _request_hash, _require, _run, _summary
from .tree import AgentTree


def _digest(value):
    return sha256(canonical(value).encode()).hexdigest()


class ControlledSteps:
    """Bind an operator-provided admission to exactly one existing root."""

    def __init__(self, path, run_id, revision, cfg, *, create):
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
                initial = canonical(AgentTree.initial(cfg["goal"]))
                db.execute("""INSERT INTO step_trees(tenant,project,run_id,admission,state,record_hash)
                              VALUES (?,?,?,?,?,?)""",
                           (*self.key, self.manager.subject, initial, _record_hash(db, self.key, 0, initial)))
            self._tree(db)

    def _tree(self, db):
        tree = _checked_tree(db, _run(db, self.scope, self.run_id))
        _require(tree and tree["admission"] == self.manager.subject, "conflict")
        return tree

    def step(self, actor, verify, raw, delivery_id):
        with self.control._transaction() as db:
            # Recheck the certificate after acquiring the same lock as suspend.
            if actor not in self.actors or verify(self.run_id, actor) != self.manager:
                raise PermissionError("denied")
            row = _run(db, self.scope, self.run_id)
            if row["state"] == "suspended":
                raise PermissionError("denied")
            turn = _Turn(db, self, row, actor, delivery_id)
            try:
                # Validate the complete response before committing any changes.
                return host_step(turn, raw, delivery_id=delivery_id)
            except _Rejected:
                pass  # Commit a known rejection once without advancing the tree.
        raise ValueError("tool_rejected")


class _Rejected(ValueError):
    pass


class _Turn:
    """Transaction-local implementation of the host_step adapter contract."""

    def __init__(self, db, service, row, actor, delivery_id):
        self.db, self.service, self.row = db, service, row
        self.run_id, self.actor, self.delivery_id = service.run_id, actor, delivery_id

    def call_tool(self, request, *, version, checkpoint, call_id):
        key = *self.service.key, call_id
        at = datetime.now(UTC).isoformat()
        tree = self.service._tree(self.db)
        if request["name"] not in json.loads(self.row["scope"]):
            raise PermissionError("denied")
        digest = _digest([version, checkpoint, request])
        prior = self.db.execute("""SELECT actor,request_hash,receipt FROM step_calls
                                   WHERE tenant=? AND project=? AND run_id=? AND call_id=?""", key).fetchone()
        if prior:
            if prior["actor"] != self.actor:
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
            self.db.execute("""INSERT INTO step_calls
                               (tenant,project,run_id,call_id,actor,request_hash,receipt,event,seq,at)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            (*key, self.actor, digest, receipt, event, seq, at))
            current = seq if seq is not None else checkpoint
            saved = canonical(state) if seq is not None else tree["state"]
            record_hash = _record_hash(self.db, self.service.key, current, saved)
            self.db.execute("""UPDATE step_trees SET checkpoint=?,state=?,record_hash=?
                               WHERE tenant=? AND project=? AND run_id=?""",
                            (current, saved, record_hash, *self.service.key))
        self.db.execute("""INSERT INTO step_deliveries(tenant,project,run_id,call_id,delivery_id,at)
                           VALUES (?,?,?,?,?,?)""", (*key, self.delivery_id, at))
        if receipt is None:
            raise _Rejected
        return json.loads(receipt)
