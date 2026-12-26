"""PostgreSQL run admission and cancellation on the disposable manager-db sidecar."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest import TestCase
from uuid import UUID, uuid4

from pach_harness.broker_step import TASK
from pach_harness.live_pach import _encode, _sha
from pach_harness.native_identity import Principal
from pach_harness.postgres_control import GOAL, PostgresControl
from pach_harness.postgres_dispatch import _RPC, PostgresDispatchStore
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.run_control import ControlError


PROJECT = "pam-control"
REVISION = "c" * 64
MANAGER = Principal("requester", "alpha", PROJECT, "manager", "robot:manager")
OBSERVER = Principal("reader", "alpha", PROJECT, "observer", "robot:reader")


def packet(run):
    common = dict(schema=1, tenant="alpha", project=PROJECT, dispatch_id=run,
                  attempt_id=uuid4().hex)
    return dict(common, input_commit=uuid4().hex, spec_commit=uuid4().hex,
                packet_sha256=_sha(_encode(dict(common, task_sha256=_sha(TASK)))))


def result(delivery):
    return dict(delivery_id=delivery, sandbox_id="vm-control", deleted=True,
                result=dict(decision="HOLD", shortfall_m=100), policy_sha256="f"*64)


def exercise(session):
    check = TestCase()
    db = PostgresStore("alpha", PROJECT, lambda: session("tenant_a"))
    ledger = uuid4().hex
    with closing(PostgresDispatchStore(db, ledger, initialize=True)) as dispatch:
        control = PostgresControl(dispatch, REVISION)

        def submit(key):
            return control.submit(MANAGER, key, GOAL, REVISION, 1)["run_id"]

        def release(key):
            binding = packet(submit(key))
            dispatch.bind(binding)
            receipt = dispatch.register(binding)
            reply = dispatch.release(binding, receipt)
            return binding, receipt["reservation_id"], reply["delivery_id"]

        with check.assertRaises(ControlError):
            PostgresControl(dispatch, "a"*64)
        with check.assertRaises(ValueError):
            dispatch.bind(packet(uuid4().hex))
        with check.assertRaises(StoreError):
            db.enqueue(uuid4(), "a"*64, uuid4(), "b"*64)
        with db._transaction() as cur:
            cur.execute("""SELECT has_table_privilege('pam.control_runs','SELECT'),
                            has_table_privilege('pam.control_runs','UPDATE'),
                            has_function_privilege(
                              'pam.dispatch_inner(text,uuid,bigint,text,text,uuid,uuid,text)','EXECUTE')""")
            check.assertEqual(cur.fetchone(), (False, False, False))

        cancelled = submit("cancelled")
        check.assertEqual(submit("cancelled"), cancelled)
        with check.assertRaises(ValueError):
            dispatch.bind(dict(packet(cancelled), packet_sha256="0"*64))
        control.suspend(MANAGER, cancelled)
        with check.assertRaises(ValueError):
            dispatch.bind(packet(cancelled))
        check.assertEqual(control.inspect(OBSERVER, cancelled)["remaining"], 1)

        reserved = packet(submit("reserved"))
        dispatch.bind(reserved)
        receipt = dispatch.register(reserved)
        control.suspend(MANAGER, reserved["dispatch_id"])
        with check.assertRaises(ValueError):
            dispatch.release(reserved, receipt)

        def concurrent_claim(cur, args):
            binding, reservation, delivery = args
            cur.execute(_RPC, (PROJECT, UUID(ledger), dispatch._generation, "claim",
                               _encode(binding).decode(), UUID(reservation), UUID(delivery), None))
            return cur.fetchone()[4]

        refused = release("cancel-before-claim")
        # Establish a repeatable-read snapshot *before* a different session
        # suspends the run. That snapshot may never confer a grant.
        with check.assertRaisesRegex(StoreError, "^conflict$"):
            with db._transaction() as cur:
                control.suspend(MANAGER, refused[0]["dispatch_id"])
                concurrent_claim(cur, refused)
        with check.assertRaises(ValueError):
            dispatch.claim(*refused)
        check.assertEqual(dispatch.inspect(refused[0])["claims"], 0)

        race = release("race")
        start = Barrier(2, timeout=10)

        def compete(_):
            try:
                with db._transaction() as cur:
                    start.wait()
                    return concurrent_claim(cur, race)
            except StoreError as error:
                check.assertEqual(str(error), "conflict")
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            check.assertEqual(sorted(pool.map(compete, range(2))), [False, True])
        consumed = race[0]["dispatch_id"]
        check.assertEqual(control.inspect(OBSERVER, consumed)["state"], "held")
        check.assertEqual(control.export(OBSERVER, consumed)["status"], "pending")
        check.assertEqual(control.suspend(MANAGER, consumed)["remaining"], 0)
        dispatch.complete(*race, result(race[2]))
        check.assertEqual(control.inspect(OBSERVER, consumed)["state"], "suspended")
        check.assertEqual(control.export(OBSERVER, consumed)["status"], "pending")
        check.assertEqual(dispatch.inspect(race[0])["state"], "completed")

        done = release("ok")
        check.assertTrue(dispatch.claim(*done)["claimed"])
        dispatch.complete(*done, result(done[2]))
        check.assertFalse(dispatch.claim(*done)["claimed"])
        ident = done[0]["dispatch_id"]
        row = control.export(OBSERVER, ident)
        check.assertEqual(row["status"], "ready")
        check.assertEqual(row["state"], "completed")
        check.assertEqual([row[k] for k in ("reservations", "deliveries", "claims", "remaining")],
                          [1, 1, 1, 0])
        with check.assertRaises(ControlError):
            control.suspend(MANAGER, ident)
        with closing(PostgresDispatchStore(db, ledger)) as fresh:
            reopened = PostgresControl(fresh, REVISION)
            with check.assertRaises(ControlError):
                control.inspect(OBSERVER, ident)
            check.assertEqual(reopened.export(OBSERVER, ident), row)
            check.assertEqual(reopened.submit(MANAGER, "ok", GOAL, REVISION, 1)["run_id"], ident)
            check.assertEqual(reopened.inspect(OBSERVER, consumed)["state"], "suspended")
    print("PostgreSQL companion control verified")
