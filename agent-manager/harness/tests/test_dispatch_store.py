import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from threading import Barrier

from pach_harness.dispatch_store import DispatchStore


BINDING = dict(schema=1, tenant="t1", project="pam-demo", dispatch_id="a" * 32,
               attempt_id="b" * 32, input_commit="c" * 32, spec_commit="d" * 32,
               packet_sha256="e" * 64)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "dispatch.sqlite"
        self.store = DispatchStore(self.path)
        self.addCleanup(self.store.close)

    def race(self, operation):
        barrier = Barrier(4, timeout=10)

        def worker(_):
            with closing(DispatchStore(self.path)) as other:
                barrier.wait()
                return operation(other)

        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(worker, range(4)))

    def audit(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [row[0] for row in db.execute(
                "SELECT state FROM dispatch_events WHERE tenant=? AND dispatch_id=? ORDER BY seq",
                (BINDING["tenant"], BINDING["dispatch_id"]))]

    def test_reservation_survives_restart_and_duplicate_bind(self):
        self.assertEqual(S_IMODE(self.path.stat().st_mode), 0o600)
        with self.assertRaises(ValueError):
            self.store.register(BINDING)
        self.assertEqual(self.store.bind(BINDING), {"state": "bound"})
        self.assertEqual(self.store.inspect(BINDING), {
            "state": "bound", "reservations": 0, "deliveries": 0, "claims": 0, "receipt": None})
        receipt = self.store.register(BINDING)
        self.assertRegex(receipt["reservation_id"], "^[a-f0-9]{32}$")
        self.assertEqual(receipt, dict(BINDING, reservation_id=receipt["reservation_id"]))
        self.store.close()
        with closing(DispatchStore(self.path)) as reopened:
            self.assertEqual(reopened.bind(BINDING), {"state": "bound"})
            self.assertEqual(reopened.register(BINDING), receipt)
            self.assertEqual(reopened.inspect(BINDING), {
                "state": "reserved", "reservations": 1, "deliveries": 0, "claims": 0,
                "receipt": receipt})
        self.assertEqual(self.audit(), ["bound", "reserved"])

    def test_concurrent_registration_creates_one_reservation(self):
        def reserve(store):
            store.bind(BINDING)
            return store.register(BINDING)

        results = self.race(reserve)
        self.assertEqual(results, [results[0]] * 4)
        self.assertEqual(self.audit(), ["bound", "reserved"])

    def test_exact_schema(self):
        invalid = [None, {}, dict(BINDING, extra="x"), dict(BINDING, schema=True),
                   dict(BINDING, schema=1.0), dict(BINDING, schema=2),
                   dict(BINDING, tenant="bad-"), dict(BINDING, project="p" * 64),
                   dict(BINDING, project="-x"), dict(BINDING, tenant="X"),
                   dict(BINDING, dispatch_id=42), dict(BINDING, attempt_id="0" * 31),
                   dict(BINDING, spec_commit="A" * 32), dict(BINDING, input_commit="x" * 32),
                   dict(BINDING, packet_sha256="0" * 63)]
        for binding in invalid:
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                self.store.bind(binding)
        self.assertEqual(self.audit(), [])

    def test_cross_tenant_and_mutated_bindings(self):
        self.store.bind(BINDING)
        original = self.store.register(BINDING)
        for key, value in (("tenant", "other"), ("project", "other"), ("attempt_id", "0" * 32),
                           ("dispatch_id", "0" * 32), ("input_commit", "0" * 32),
                           ("spec_commit", "0" * 32), ("packet_sha256", "0" * 64)):
            changed = dict(BINDING, **{key: value})
            for method in (self.store.bind, self.store.inspect, self.store.register):
                with self.subTest(key=key, method=method.__name__), self.assertRaises(ValueError):
                    method(changed)
        with self.assertRaises(ValueError):  # same attempt under a fresh dispatch
            self.store.bind(dict(BINDING, dispatch_id="1" * 32, input_commit="2" * 32))
        other = dict(BINDING, tenant="other", project="other")
        self.store.bind(other)
        self.assertNotEqual(self.store.register(other)["reservation_id"], original["reservation_id"])
        self.assertEqual(self.store.register(BINDING), original)

    def test_history_is_append_only_and_rolls_back_with_reservation(self):
        self.store.bind(BINDING)
        with closing(sqlite3.connect(self.path)) as db:
            for sql in ("UPDATE dispatches SET project='other'", "DELETE FROM dispatch_events",
                        "UPDATE dispatch_events SET state='reserved'"):
                with self.assertRaises(sqlite3.IntegrityError), db:
                    db.execute(sql)
            db.execute("""CREATE TRIGGER refuse_event BEFORE INSERT ON dispatch_events
                          BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
        with self.assertRaises(ValueError):
            self.store.register(BINDING)
        self.assertEqual(self.store.inspect(BINDING)["state"], "bound")
        self.assertEqual(self.audit(), ["bound"])

    def test_refuses_incompatible_database(self):
        unknown = self.path.with_name("foreign.sqlite")
        with closing(sqlite3.connect(unknown)) as db:
            db.execute("CREATE TABLE unrelated (value INTEGER)")
        with self.assertRaises(ValueError):
            DispatchStore(unknown)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            DispatchStore(self.path)

    def test_release_requires_exact_registered_receipt(self):
        self.store.bind(BINDING)
        with self.assertRaises(ValueError):
            self.store.release(BINDING, dict(BINDING, reservation_id="1" * 32))
        receipt = self.store.register(BINDING)
        for invalid in (None, BINDING, dict(receipt, extra=1), dict(receipt, schema=True),
                        dict(receipt, schema=1.0), dict(receipt, tenant="other"),
                        dict(receipt, packet_sha256="a" * 64),
                        dict(receipt, reservation_id="1" * 32)):
            with self.subTest(receipt=invalid), self.assertRaises(ValueError):
                self.store.release(BINDING, invalid)
        with self.assertRaises(ValueError):
            self.store.claim(BINDING, receipt["reservation_id"], "0" * 32)
        self.assertEqual(self.audit(), ["bound", "reserved"])
        self.assertEqual(self.store.inspect(BINDING)["deliveries"], 0)

    def test_racing_release_and_claim_have_one_winner(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)
        deliveries = self.race(lambda store: store.release(BINDING, receipt))
        self.assertEqual(deliveries, [deliveries[0]] * 4)
        delivery = deliveries[0]["delivery_id"]
        self.assertRegex(delivery, "^[a-f0-9]{32}$")
        self.assertEqual(deliveries[0], {"state": "released", "delivery_id": delivery})
        self.assertEqual(self.store.inspect(BINDING), {
            "state": "released", "reservations": 1, "deliveries": 1, "claims": 0,
            "receipt": receipt})
        claims = self.race(lambda store: store.claim(BINDING, receipt["reservation_id"], delivery))
        self.assertEqual(claims.count({"delivery_id": delivery, "claimed": True}), 1)
        self.assertEqual(claims.count({"delivery_id": delivery, "claimed": False}), 3)
        self.assertEqual(self.audit(), ["bound", "reserved", "released", "claimed"])

    def test_lost_replies_across_restart_never_regrant(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)
        delivery = self.store.release(BINDING, receipt)
        self.store.close()
        with closing(DispatchStore(self.path)) as broker:
            self.assertEqual(broker.release(BINDING, receipt), delivery)
            broker.claim(BINDING, receipt["reservation_id"], delivery["delivery_id"])
        with closing(DispatchStore(self.path)) as restarted:
            restarted.bind(BINDING)
            self.assertEqual(restarted.register(BINDING), receipt)
            self.assertEqual(restarted.release(BINDING, receipt), delivery)
            self.assertEqual(restarted.claim(BINDING, receipt["reservation_id"], delivery["delivery_id"]),
                             {"delivery_id": delivery["delivery_id"], "claimed": False})
            self.assertEqual(restarted.inspect(BINDING), {
                "state": "claimed", "reservations": 1, "deliveries": 1, "claims": 1,
                "receipt": receipt})
        self.assertEqual(self.audit(), ["bound", "reserved", "released", "claimed"])

    def test_tenant_isolation_in_outbox(self):
        other = dict(BINDING, tenant="other", project="other")
        self.store.bind(BINDING)
        self.store.bind(other)
        receipt = self.store.register(BINDING)
        self.store.register(other)
        delivery = self.store.release(BINDING, receipt)["delivery_id"]
        with self.assertRaises(ValueError):
            self.store.release(other, dict(receipt, tenant="other", project="other"))
        with self.assertRaises(ValueError):
            self.store.claim(other, receipt["reservation_id"], delivery)
        self.assertEqual(self.store.inspect(other)["state"], "reserved")
        self.assertTrue(self.store.claim(BINDING, receipt["reservation_id"], delivery)["claimed"])

    def test_delivery_and_claim_each_roll_back_with_their_event(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)

        def check_rollback(operation, state):
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("""CREATE TRIGGER refuse_event BEFORE INSERT ON dispatch_events
                              BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
                with self.assertRaises(ValueError):
                    operation()
                db.execute("DROP TRIGGER refuse_event")
            self.assertEqual(self.store.inspect(BINDING)["state"], state)
            self.assertEqual(self.audit()[-1], state)
            return operation()

        delivery = check_rollback(lambda: self.store.release(BINDING, receipt), "reserved")
        check_rollback(lambda: self.store.claim(BINDING, receipt["reservation_id"],
                                                delivery["delivery_id"]), "released")
        self.assertEqual(self.audit(), ["bound", "reserved", "released", "claimed"])

    def test_upgrade_preserves_version_one_receipts(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)
        self.store.close()
        # Recreate the version-one schema in this private test database.
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE dispatch_completions")
            db.execute("DROP TABLE dispatch_ledger")
            db.execute("DROP TABLE dispatch_claims")
            db.execute("DROP TABLE dispatch_outbox")
            db.execute("PRAGMA user_version=1")
        with closing(DispatchStore(self.path)) as upgraded:
            self.assertEqual(upgraded.register(BINDING), receipt)
            self.assertEqual(upgraded.release(BINDING, receipt)["state"], "released")
        self.assertEqual(self.audit(), ["bound", "reserved", "released"])

    def test_missing_or_skipped_claim_cannot_authorize_work(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)
        delivery = self.store.release(BINDING, receipt)["delivery_id"]
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER skip_claim BEFORE INSERT ON dispatch_claims
                          BEGIN SELECT RAISE(IGNORE); END""")
            with self.assertRaises(ValueError):
                self.store.claim(BINDING, receipt["reservation_id"], delivery)
            self.assertEqual(self.store.inspect(BINDING)["claims"], 0)
            db.execute("DROP TRIGGER dispatch_claims_audit")
        with self.assertRaises(ValueError):
            DispatchStore(self.path)

    def test_claim_requires_both_typed_ids(self):
        self.store.bind(BINDING)
        receipt = self.store.register(BINDING)
        reservation = receipt["reservation_id"]
        delivery = self.store.release(BINDING, receipt)["delivery_id"]
        with self.assertRaises(TypeError):
            self.store.claim(BINDING)
        with self.assertRaises(TypeError):
            self.store.claim(BINDING, reservation)
        for invalid in (None, True, 1, "", "a" * 31, "A" * 32, "g" * 32, "0" * 32 + "\n"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.store.claim(BINDING, invalid, delivery)
                with self.assertRaises(ValueError):
                    self.store.claim(BINDING, reservation, invalid)
        self.assertEqual(self.store.inspect(BINDING)["claims"], 0)
        self.assertTrue(self.store.claim(BINDING, reservation, delivery)["claimed"])

    def test_substituted_ids_neither_consume_nor_replay_claim(self):
        def release(binding):
            self.store.bind(binding)
            receipt = self.store.register(binding)
            return receipt["reservation_id"], self.store.release(binding, receipt)["delivery_id"]

        reservation, delivery = release(BINDING)
        other = dict(BINDING, tenant="other", project="other")
        foreign_reservation, foreign_delivery = release(other)
        for expected in (True, False):
            for pair in ((foreign_reservation, delivery), (reservation, foreign_delivery),
                         (foreign_reservation, foreign_delivery), (delivery, reservation)):
                with self.subTest(pair=pair, first=expected), self.assertRaises(ValueError):
                    self.store.claim(BINDING, *pair)
            self.assertEqual(self.store.claim(BINDING, reservation, delivery),
                             {"delivery_id": delivery, "claimed": expected})
        self.assertEqual(self.audit(), ["bound", "reserved", "released", "claimed"])
        self.assertEqual(self.store.inspect(other)["claims"], 0)


class LedgerTests(unittest.TestCase):
    ledger_id = "0d" * 16

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "pinned ledger.sqlite"

    def open_store(self, *, initialize=False):
        store = DispatchStore(self.path, ledger_id=self.ledger_id, initialize=initialize)
        self.addCleanup(store.close)
        return store

    def test_initialize_requires_explicit_id_and_fresh_path(self):
        for invalid in (None, True, 1, "", "F" * 32, "1" * 31, "a" * 32 + "\n", "g" * 32):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                DispatchStore(self.path, ledger_id=invalid, initialize=True)
        with self.assertRaises(ValueError):
            DispatchStore(":memory:", ledger_id=self.ledger_id, initialize=True)
        with self.assertRaises(ValueError):
            DispatchStore(self.path, ledger_id=self.ledger_id, initialize=1)
        self.assertFalse(self.path.exists())
        first = self.open_store(initialize=True)
        self.assertEqual(S_IMODE(self.path.stat().st_mode), 0o600)
        with self.assertRaises(ValueError):
            self.open_store(initialize=True)
        first.bind(BINDING)  # Failed startups never replace the active writer.

    def test_restart_refuses_missing_empty_unpinned_and_newer_files(self):
        with self.assertRaises(ValueError):
            self.open_store()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaises(ValueError):
            self.open_store()
        self.assertEqual(self.path.stat().st_size, 0)
        with self.assertRaises(ValueError):
            self.open_store(initialize=True)
        with closing(DispatchStore(self.path)) as offline:
            offline.bind(BINDING)
            with self.assertRaises(ValueError):
                self.open_store()
        self.path = self.path.with_name("newer.sqlite")
        self.open_store(initialize=True).close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            self.open_store()

    def test_wrong_or_missing_identity_never_takes_ownership(self):
        first = self.open_store(initialize=True)
        for ledger_id in (None, "f" * 32):
            with self.subTest(ledger_id=ledger_id), self.assertRaises(ValueError):
                DispatchStore(self.path, ledger_id=ledger_id)
        first.bind(BINDING)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM dispatch_ledger")
        with self.assertRaises(ValueError):
            first.register(BINDING)
        with self.assertRaises(ValueError):
            self.open_store()
        with self.assertRaises(ValueError):
            DispatchStore(self.path)

    def test_replacement_fences_every_write_and_restart_keeps_claim_consumed(self):
        first = self.open_store(initialize=True)
        first.bind(BINDING)
        receipt = first.register(BINDING)
        release = first.release(BINDING, receipt)
        ids = receipt["reservation_id"], release["delivery_id"]
        replacement = self.open_store()
        for call, args in ((first.bind, ()), (first.register, ()),
                           (first.release, (receipt,)), (first.claim, ids)):
            with self.subTest(call=call.__name__), self.assertRaisesRegex(ValueError, "Stale"):
                call(BINDING, *args)
        self.assertEqual(replacement.inspect(BINDING)["claims"], 0)
        self.assertTrue(replacement.claim(BINDING, *ids)["claimed"])
        replacement.close()
        with self.assertRaisesRegex(ValueError, "Stale"):
            first.claim(BINDING, *ids)
        reopened = self.open_store()
        self.assertFalse(reopened.claim(BINDING, *ids)["claimed"])
        self.assertEqual(reopened.inspect(BINDING)["claims"], 1)

    def test_racing_replacements_leave_only_latest_generation_writable(self):
        self.open_store(initialize=True).close()
        ready = Barrier(4, timeout=10)

        def replace(_):
            with closing(DispatchStore(self.path, ledger_id=self.ledger_id)) as store:
                ready.wait()
                try:
                    store.bind(BINDING)
                except ValueError as exc:
                    self.assertIn("Stale", str(exc))
                    return False
                return True

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(replace, range(4))), 1)
        self.assertEqual(self.open_store().inspect(BINDING)["state"], "bound")

    def release(self, store):
        store.bind(BINDING)
        receipt = store.register(BINDING)
        delivery = store.release(BINDING, receipt)["delivery_id"]
        execution = dict(delivery_id=delivery, sandbox_id="vm-001", deleted=True,
                         policy_sha256="a" * 64, result=dict(decision="HOLD", shortfall_m=100))
        return receipt["reservation_id"], delivery, execution

    def test_completed_replay_survives_replacement_and_lost_reply(self):
        first = self.open_store(initialize=True)
        reservation, delivery, execution = self.release(first)
        args = BINDING, reservation, delivery
        with self.assertRaises(ValueError):
            first.complete(*args, execution)
        self.assertTrue(first.claim(*args)["claimed"])
        self.assertNotIn("execution", first.inspect(BINDING))
        new = self.open_store()
        with self.assertRaisesRegex(ValueError, "Stale"):
            first.complete(*args, execution)
        self.assertFalse(new.claim(*args)["claimed"])
        self.assertEqual(new.inspect(BINDING)["state"], "claimed")
        response = {"state": "completed", "delivery_id": delivery}
        self.assertEqual(new.complete(*args, execution), response)
        new.close()

        restarted = self.open_store()
        reordered = dict(reversed(list(execution.items())))
        self.assertEqual(restarted.complete(*args, reordered), response)
        self.assertFalse(restarted.claim(*args)["claimed"])
        self.assertEqual(restarted.inspect(BINDING), {
            "state": "completed", "reservations": 1, "deliveries": 1, "claims": 1,
            "receipt": dict(BINDING, reservation_id=reservation), "execution": execution})
        with self.assertRaises(ValueError):
            restarted.complete(*args, dict(execution, sandbox_id="vm-002"))
        with closing(sqlite3.connect(self.path)) as db:
            events = list(db.execute("SELECT state FROM dispatch_events ORDER BY seq"))
            self.assertEqual([row[0] for row in events],
                             ["bound", "reserved", "released", "claimed", "completed"])
            for sql in ("DELETE FROM dispatch_completions",
                        "UPDATE dispatch_completions SET execution='{}'"):
                with self.assertRaises(sqlite3.IntegrityError), db:
                    db.execute(sql)

    def test_completion_rejects_untrusted_ids_and_malformed_execution(self):
        store = self.open_store(initialize=True)
        reservation, delivery, execution = self.release(store)
        store.claim(BINDING, reservation, delivery)
        for binding, rid, did in ((dict(BINDING, tenant="other"), reservation, delivery),
                                  (BINDING, "2" * 32, delivery), (BINDING, reservation, "3" * 32),
                                  (BINDING, None, delivery), (BINDING, reservation, 1)):
            with self.assertRaises(ValueError):
                store.complete(binding, rid, did, execution)
        for changes in ({"delivery_id": "1" * 32}, {"delivery_id": None}, {"deleted": 1},
                        {"deleted": False}, {"sandbox_id": ""}, {"sandbox_id": "x" * 129},
                        {"sandbox_id": "/vm"}, {"sandbox_id": 1}, {"policy_sha256": None},
                        {"policy_sha256": "A" * 64}, {"policy_sha256": "0" * 63},
                        {"extra": True}, {"result": []}, {"result": {}},
                        {"result": dict(decision="PASS", shortfall_m=100)},
                        {"result": dict(decision="HOLD", shortfall_m=100.0)},
                        {"result": dict(decision="HOLD", shortfall_m=True)},
                        {"result": dict(decision="HOLD", shortfall_m=0)},
                        {"result": dict(decision="HOLD", shortfall_m=100, extra=True)}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                store.complete(BINDING, reservation, delivery, execution | changes)
        for missing in (None, {}, []):
            with self.assertRaises(ValueError):
                store.complete(BINDING, reservation, delivery, missing)
        self.assertEqual(store.inspect(BINDING)["state"], "claimed")
        self.assertFalse(store.claim(BINDING, reservation, delivery)["claimed"])

    def test_completion_rollback_keeps_consumed_claim(self):
        store = self.open_store(initialize=True)
        reservation, delivery, execution = self.release(store)
        store.claim(BINDING, reservation, delivery)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER refuse_event BEFORE INSERT ON dispatch_events
                          BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
            with self.assertRaises(ValueError):
                store.complete(BINDING, reservation, delivery, execution)
            db.execute("DROP TRIGGER refuse_event")
        reopened = self.open_store()
        self.assertEqual(reopened.inspect(BINDING)["state"], "claimed")
        self.assertFalse(reopened.claim(BINDING, reservation, delivery)["claimed"])
        reopened.complete(BINDING, reservation, delivery, execution)
        self.assertEqual(reopened.inspect(BINDING)["execution"], execution)

    def test_upgrade_preserves_consumed_claim(self):
        store = self.open_store(initialize=True)
        reservation, delivery, execution = self.release(store)
        store.claim(BINDING, reservation, delivery)
        store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE dispatch_completions")
            db.execute("PRAGMA user_version=3")
        upgraded = self.open_store()
        self.assertFalse(upgraded.claim(BINDING, reservation, delivery)["claimed"])
        upgraded.complete(BINDING, reservation, delivery, execution)
        self.assertEqual(upgraded.inspect(BINDING)["execution"], execution)

    def test_concurrent_conflicting_completions_persist_one_result(self):
        store = self.open_store(initialize=True)
        reservation, delivery, execution = self.release(store)
        store.claim(BINDING, reservation, delivery)
        ready = Barrier(4, timeout=10)

        def finish(sandbox):
            ready.wait()
            try:
                store.complete(BINDING, reservation, delivery, dict(execution, sandbox_id=sandbox))
            except ValueError as exc:
                self.assertIn("Conflicting", str(exc))
                return None
            return sandbox

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(finish, ("vm-1", "vm-2", "vm-1", "vm-2")))
        self.assertEqual(results.count(None), 2)
        winner = self.open_store().inspect(BINDING)["execution"]["sandbox_id"]
        self.assertEqual(results.count(winner), 2)
