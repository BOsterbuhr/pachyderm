"""Tests for the companion adapter with a simulated PostgreSQL driver."""
from dataclasses import replace
from unittest import TestCase
from uuid import uuid4

from pach_harness.companion import Conflict
from pach_harness.companion_server import _handle
from pach_harness.native_identity import Principal
from pach_harness.postgres_control import GOAL, PostgresControl
from pach_harness.postgres_dispatch import PostgresDispatchStore
from pach_harness.postgres_store import StoreError
from pach_harness.run_control import ControlError

if __package__:
    from .test_postgres_dispatch import LEDGER, manager, session
else:
    from test_postgres_dispatch import LEDGER, manager, session


RUN = uuid4()
PIN = "e"*64
CONFIG = dict(key="bounded", goal=GOAL, revision=PIN, budget=1)
MANAGER = Principal("pin", "alpha", "review", "manager", "robot:manager")
OBSERVER = replace(MANAGER, role="observer", principal="robot:observer")


def dispatch(*sessions):
    return PostgresDispatchStore(manager(session((7,)), *sessions), LEDGER.hex)


def control(*sessions):
    return PostgresControl(dispatch(session((LEDGER, "enrolled", False)), *sessions), PIN)


def request(operation="submit", **changes):
    args = CONFIG if operation == "submit" else {"run_id": RUN.hex}
    return dict(schema=1, operation=operation, tenant="alpha", project="review",
                request_id=uuid4().hex, args={**args, **changes})


class PostgresControlTests(TestCase):
    def test_enrollment_and_submission_pins(self):
        db, created = session((LEDGER, "enrolled", False)), session((RUN, "submitted", False))
        store = PostgresControl(dispatch(db, created), PIN)
        self.assertEqual(db.cur.execute.call_args.args[1], ("review", LEDGER, 7, PIN, "enroll", None, None))
        status, msg = _handle(store, MANAGER, request())
        self.assertEqual(status, 200)
        self.assertEqual(msg["result"], dict(tenant="alpha", project="review", run_id=RUN.hex,
                                              state="active", revision=PIN, remaining=1, budget=1))
        self.assertEqual(created.cur.execute.call_args.args[1],
                         ("review", LEDGER, 7, PIN, "submit", "bounded", None))

    def test_authority_and_fixed_program(self):
        store = control()
        for principal in (OBSERVER, replace(MANAGER, role="worker"),
                          replace(MANAGER, tenant="beta"), replace(MANAGER, project="other")):
            with self.assertRaises(PermissionError):
                _handle(store, principal, request())
            with self.assertRaises(PermissionError):
                _handle(store, principal, request("suspend"))
        with self.assertRaises(PermissionError):
            _handle(store, replace(MANAGER, role="worker"), request("inspect"))
        for wrong in (dict(goal="Other"), dict(revision="b"*64), dict(budget=2)):
            with self.assertRaises(Conflict):
                _handle(store, MANAGER, request(**wrong))
        for change in (dict(budget=True), dict(key=""), dict(key="key\n")):
            with self.assertRaises(ControlError):
                store.submit(MANAGER, **(CONFIG | change))

    def test_held_and_suspended_exports_never_become_ready(self):
        for phase, suspended, state, remaining in (
                ("submitted", False, "active", 1), ("bound", True, "suspended", 1),
                ("reserved", False, "active", 1), ("released", False, "active", 1),
                ("claimed", False, "held", 0), ("completed", True, "suspended", 0),
                ("completed", False, "completed", 0)):
            db = session((RUN, phase, suspended))
            status, msg = _handle(control(db), OBSERVER, request("export"))
            self.assertEqual(db.cur.execute.call_args.args[1][-3:], ("inspect", None, RUN))
            result = msg["result"]
            self.assertEqual((result["state"], result["remaining"]), (state, remaining))
            self.assertEqual((status, result["status"]), (200, "ready") if state == "completed"
                             else (202, "pending"))
            self.assertEqual(result["target_effect"], "unknown")

    def test_refuse_mismatched_or_malformed_result_and_closed_writer(self):
        for row in (None, (RUN, "done", False), (uuid4(), "completed", False),
                    (RUN, "claimed", 1), (RUN, "bound", False)):
            db = session(row)
            with self.assertRaises(StoreError):
                control(db).suspend(MANAGER, RUN.hex)
            db.rollback.assert_called_once()
        with self.assertRaises(StoreError):
            PostgresControl(dispatch(session((uuid4(), "enrolled", False))), PIN)
        store = dispatch()
        store.close()
        with self.assertRaises(ControlError):
            PostgresControl(store, PIN)

    def test_conflict_and_unavailable_have_distinct_transport_results(self):
        missing = RuntimeError("sensitive")
        missing.sqlstate = "P0002"
        store = control(session(missing), session(missing), session(OSError("sensitive")))
        with self.assertRaises(PermissionError):
            _handle(store, OBSERVER, request("inspect"))
        with self.assertRaises(Conflict):
            _handle(store, MANAGER, request("suspend"))
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            _handle(store, MANAGER, request())
