"""One dedicated manager login and one pinned dispatch ledger per project."""
import json
import re
from threading import Lock
from uuid import UUID

from .dispatch_store import _binding, _execution
from .postgres_store import PostgresStore, StoreError


_WRITER = "SELECT pam.dispatch_writer(%s::text,%s::uuid,%s::boolean)"
_RPC = """SELECT * FROM pam.dispatch_rpc(
            %s::text,%s::uuid,%s::bigint,%s::text,%s::text,%s::uuid,%s::uuid,%s::text)"""


def _id(value):
    if type(value) is not str or not re.fullmatch("[a-f0-9]{32}", value):
        raise ValueError("Invalid dispatch identity")
    return UUID(value)


def _check(condition):
    if not condition:
        raise StoreError("conflict")


class PostgresDispatchStore:
    """Same six operations as DispatchStore, with no credential or network handling.

    A successful reopen fences older listeners, including their reads. Each
    call gets a new checked session. A lost commit response never triggers a
    retry. Reconcile by inspecting the original binding and receipt.
    """

    def __init__(self, store: PostgresStore, ledger_id: str, *, initialize: bool = False):
        if not isinstance(store, PostgresStore) or type(initialize) is not bool:
            raise ValueError("Invalid dispatch configuration")
        self._store = store
        self._lock = Lock()
        self._ledger = _id(ledger_id)
        self._generation = self._query(_WRITER, (store.project, self._ledger, initialize))

    def close(self):
        with self._lock:
            self._generation = None

    def _query(self, sql, args):
        try:
            with self._store._transaction() as cur:
                cur.execute(sql, args)
                row = cur.fetchone()
                if sql == _WRITER:
                    _check(row and len(row) == 1 and type(row[0]) is int and row[0] >= 1)
                    return row[0]
                _check(row and len(row) == 5)
                reservation, delivery, claimed, execution, granted = row
                operation, _, rid, did, receipt = args[3:]
                _check(type(claimed) is bool and type(granted) is bool)
                _check(reservation is None or type(reservation) is UUID)
                _check(delivery is None or (reservation is not None and type(delivery) is UUID))
                _check(not claimed or delivery is not None)
                _check(not granted or (claimed and operation == "claim" and execution is None))
                _check(operation != "register" or reservation is not None)
                _check(operation != "release" or delivery is not None)
                _check(rid is None or rid == reservation)
                _check(did is None or (did == delivery and claimed))
                _check(receipt is None or receipt == execution)
                if execution is not None:
                    _check(claimed and type(execution) is str)
                    _check(_execution(json.loads(execution), delivery.hex) == execution)
                return row
        except StoreError as error:
            if str(error) == "conflict":
                raise ValueError("Dispatch conflict or stale writer") from None
            raise

    def _rpc(self, operation, binding, reservation=None, delivery=None, execution=None):
        if (binding["tenant"], binding["project"]) != (self._store.tenant, self._store.project):
            raise ValueError("Foreign dispatch scope")
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":"))
        with self._lock:
            if self._generation is None:
                raise ValueError("Closed dispatch store")
            return self._query(_RPC, (self._store.project, self._ledger, self._generation,
                                      operation, encoded, reservation, delivery, execution))

    def bind(self, binding):
        self._rpc("bind", _binding(binding))
        return {"state": "bound"}

    def register(self, binding):
        b = _binding(binding)
        reservation, *_ = self._rpc("register", b)
        return dict(b, reservation_id=reservation.hex)

    def release(self, binding, receipt):
        b = _binding(binding)
        if type(receipt) is not dict:
            raise ValueError("Expected a reservation receipt")
        supplied = receipt.copy()
        reservation = _id(supplied.pop("reservation_id", None))
        if _binding(supplied) != b:
            raise ValueError("Mismatched reservation receipt")
        _, delivery, *_ = self._rpc("release", b, reservation)
        return {"state": "released", "delivery_id": delivery.hex}

    def claim(self, binding, reservation_id, delivery_id, /):
        *_, granted = self._rpc("claim", _binding(binding), _id(reservation_id), _id(delivery_id))
        return {"delivery_id": delivery_id, "claimed": granted}

    def complete(self, binding, reservation_id, delivery_id, execution):
        self._rpc("complete", _binding(binding), _id(reservation_id), _id(delivery_id),
                  _execution(execution, delivery_id))
        return {"state": "completed", "delivery_id": delivery_id}

    def inspect(self, binding):
        b = _binding(binding)
        reservation, delivery, claimed, execution, _ = self._rpc("inspect", b)
        state = "reserved" if reservation else "bound"
        if delivery:
            state = "claimed" if claimed else "released"
        result = {"state": state, "reservations": int(reservation is not None),
                  "deliveries": int(delivery is not None), "claims": int(claimed),
                  "receipt": dict(b, reservation_id=reservation.hex) if reservation else None}
        if execution is not None:
            result.update(state="completed", execution=json.loads(execution))
        return result
