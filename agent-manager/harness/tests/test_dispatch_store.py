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
