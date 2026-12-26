"""One native synthetic review per companion submission, on the dispatch ledger."""
from uuid import UUID

from .postgres_dispatch import PostgresDispatchStore
from .postgres_store import StoreError
from .run_control import ControlError, _auth, _matches, _require, _ID, _KEY, _PIN


GOAL = "Review synthetic capacity"
_CONTROL = """SELECT * FROM pam.control(%s::text,%s::uuid,%s::bigint,%s::pam.sha256,
                                       %s::text,%s::text,%s::uuid)"""
_PHASES = ("submitted", "bound", "reserved", "released", "claimed", "completed")


class PostgresControl:
    """Enroll a fresh scope before starting the dispatch and control listeners."""

    def __init__(self, store: PostgresDispatchStore, revision: str):
        _require(isinstance(store, PostgresDispatchStore) and _matches(revision, _PIN))
        self._dispatch = store
        self._scope = store._store.tenant, store._store.project
        self._revision = revision
        self._query("enroll")

    def _query(self, operation, *, key=None, run_id=None):
        dispatch = self._dispatch
        try:
            with dispatch._lock:
                _require(dispatch._generation is not None, "conflict")
                with dispatch._store._transaction() as cur:
                    cur.execute(_CONTROL, (self._scope[1], dispatch._ledger, dispatch._generation,
                                           self._revision, operation, key, run_id))
                    row = cur.fetchone()
                    if operation == "enroll":
                        if row != (dispatch._ledger, "enrolled", False):
                            raise StoreError("refused")
                        return
                    if (not row or len(row) != 3 or type(row[0]) is not UUID or row[1] not in _PHASES
                            or type(row[2]) is not bool or (run_id and run_id != row[0])
                            or (operation == "suspend" and not row[2])):
                        raise StoreError("refused")
                    ident, phase, suspended = row
        except StoreError as error:
            if str(error) == "conflict":
                raise ControlError("denied" if operation == "inspect" else "conflict") from None
            raise
        state = {"completed": "completed", "claimed": "held"}.get(phase, "active")
        position = _PHASES.index(phase)
        return dict(tenant=self._scope[0], project=self._scope[1], run_id=ident.hex,
                    revision=self._revision, state="suspended" if suspended else state,
                    budget=1, remaining=int(position < 4), reservations=int(position >= 2),
                    deliveries=int(position >= 3), claims=int(position >= 4))

    def submit(self, principal, key, goal, revision, budget):
        _require(_auth(principal) == self._scope, "denied")
        _require(_matches(key, _KEY))
        _require(type(goal) is str and goal == GOAL and _matches(revision, _PIN)
                 and revision == self._revision and type(budget) is int and budget == 1, "conflict")
        return self._query("submit", key=key)

    def inspect(self, principal, run_id):
        _require(_auth(principal, read=True) == self._scope, "denied")
        _require(_matches(run_id, _ID))
        return self._query("inspect", run_id=UUID(run_id))

    def suspend(self, principal, run_id):
        _require(_auth(principal) == self._scope, "denied")
        _require(_matches(run_id, _ID))
        return self._query("suspend", run_id=UUID(run_id))

    def export(self, principal, run_id):
        result = self.inspect(principal, run_id)
        return result | {"status": "ready" if result["state"] == "completed" else "pending"}
