"""Fault injection at the PostgreSQL driver boundary, without a server."""
import json
import unittest
from unittest.mock import MagicMock, Mock
from uuid import uuid4

from pach_harness.postgres_dispatch import PostgresDispatchStore
from pach_harness.postgres_store import PostgresStore, StoreError


LEDGER, RID, DID = uuid4(), uuid4(), uuid4()
BINDING = dict(schema=1, tenant="alpha", project="review", dispatch_id="a" * 32,
               attempt_id="b" * 32, input_commit="c" * 32, spec_commit="d" * 32,
               packet_sha256="e" * 64)
RECEIPT = dict(BINDING, reservation_id=RID.hex)
EXECUTION = dict(delivery_id=DID.hex, sandbox_id="vm-01", deleted=True,
                 result=dict(decision="HOLD", shortfall_m=100), policy_sha256="f" * 64)
ENCODED = json.dumps(EXECUTION, sort_keys=True, separators=(",", ":"))
GRANT = (RID, DID, True, None, True)
DONE = (RID, DID, True, ENCODED, False)


def session(*results, tenant="alpha"):
    db = MagicMock(autocommit=False)
    db.info.transaction_status = 0
    db.cur = db.cursor.return_value.__enter__.return_value
    db.cur.fetchone.side_effect = [("on", "on"), (tenant,), *results]
    return db


def manager(*sessions):
    return PostgresStore("alpha", "review", Mock(side_effect=[session(), *sessions]))


class PostgresDispatchTests(unittest.TestCase):
    def test_scoped_transition_contract_and_receipt(self):
        owner = session((7,))
        writes = [session(row) for row in (
            (None, None, False, None, False), (RID, None, False, None, False),
            (RID, DID, False, None, False), GRANT, DONE, DONE, DONE)]
        store = PostgresDispatchStore(manager(owner, *writes), LEDGER.hex, initialize=True)
        self.assertEqual(owner.cur.execute.call_args.args[1], ("review", LEDGER, True))
        self.assertEqual(store.bind(BINDING), {"state": "bound"})
        self.assertEqual(store.register(BINDING), RECEIPT)
        self.assertEqual(store.release(BINDING, RECEIPT), dict(state="released", delivery_id=DID.hex))
        args = BINDING, RID.hex, DID.hex
        self.assertEqual(store.claim(*args), dict(claimed=True, delivery_id=DID.hex))
        self.assertEqual(store.complete(*args, EXECUTION), dict(state="completed", delivery_id=DID.hex))
        self.assertEqual(store.claim(*args), dict(claimed=False, delivery_id=DID.hex))
        self.assertEqual(store.inspect(BINDING),
                         dict(state="completed", reservations=1, deliveries=1, claims=1,
                              receipt=RECEIPT, execution=EXECUTION))
        for db in writes:
            sql, params = db.cur.execute.call_args.args
            self.assertNotIn(BINDING["packet_sha256"], sql)
            self.assertEqual(params[:3], ("review", LEDGER, 7))
            self.assertEqual(json.loads(params[4]), BINDING)
            db.commit.assert_called_once()
            db.close.assert_called_once()
        self.assertEqual(writes[4].cur.execute.call_args.args[1][5:], (RID, DID, ENCODED))

    def test_invalid_arguments_refused_before_connect(self):
        db = manager(session((1,)))
        for args in ((None, True), ("A" * 32, True), (LEDGER.hex, 1), ("0" * 31, False)):
            with self.assertRaises(ValueError):
                PostgresDispatchStore(db, args[0], initialize=args[1])
        store = PostgresDispatchStore(db, LEDGER.hex)
        for operation, args in (
            (store.bind, (dict(BINDING, tenant="beta"),)),
            (store.inspect, (dict(BINDING, project="other"),)),
            (store.register, (dict(BINDING, schema=True),)),
            (store.release, (BINDING, dict(RECEIPT, schema=1.0))),
            (store.release, (BINDING, dict(RECEIPT, reservation_id=None))),
            (store.claim, (BINDING, RID.hex, "a" * 32 + "\n")),
            (store.complete, (BINDING, RID.hex, DID.hex, dict(EXECUTION, deleted=False))),
        ):
            with self.assertRaises(ValueError):
                operation(*args)
        store.close()
        with self.assertRaises(ValueError):
            store.bind(BINDING)
        self.assertEqual(db.connect.call_count, 2)

    def test_stale_writer_and_changed_login(self):
        missing = RuntimeError("operator detail")
        missing.sqlstate = "P0002"
        stale, wrong = session(missing), session(tenant="beta")
        store = PostgresDispatchStore(manager(session((1,)), stale, wrong), LEDGER.hex)
        with self.assertRaisesRegex(ValueError, "stale"):
            store.register(BINDING)
        with self.assertRaisesRegex(StoreError, "^denied$"):
            store.inspect(BINDING)
        for db in (stale, wrong):
            db.rollback.assert_called_once()
            db.commit.assert_not_called()
        self.assertNotIn("dispatch_rpc", wrong.cur.execute.call_args.args[0])

    def test_no_grant_on_incomplete_or_substituted_database_reply(self):
        for row in (None, (RID, DID, False, None, True), (RID, DID, 1, None, True),
                    (RID, DID, True, ENCODED, True), (uuid4(), DID, True, None, True),
                    (RID, uuid4(), True, None, True), (RID, DID, True, None, 1)):
            db = session(row)
            store = PostgresDispatchStore(manager(session((2,)), db), LEDGER.hex)
            with self.assertRaises(ValueError):
                store.claim(BINDING, RID.hex, DID.hex)
            db.rollback.assert_called_once()
            db.commit.assert_not_called()

    def test_interrupted_commit_never_retries_or_reports_grant(self):
        db = session(GRANT)
        db.commit.side_effect = OSError("sensitive connection detail")
        backend = manager(session((3,)), db)
        store = PostgresDispatchStore(backend, LEDGER.hex)
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            store.claim(BINDING, RID.hex, DID.hex)
        self.assertEqual(backend.connect.call_count, 3)
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_completed_result_must_match_the_private_record(self):
        db = session(DONE)
        store = PostgresDispatchStore(manager(session((3,)), db), LEDGER.hex)
        with self.assertRaises(ValueError):
            store.complete(BINDING, RID.hex, DID.hex, dict(EXECUTION, sandbox_id="other"))
        db.rollback.assert_called_once()
