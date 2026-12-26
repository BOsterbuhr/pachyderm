"""Process-level lease tests against an isolated SQLite file."""
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pach_harness.store import Store


class TurnLeases(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "checkpoint.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.run_id = self.store.create("k", {}, {"state": "initial"})

    def test_owner_process_exit_and_takeover_at_exact_expiry(self):
        code = """
import os, sys
from unittest.mock import patch
from pach_harness.store import Store
store = Store(sys.argv[1])
with patch('pach_harness.store.time.time', return_value=100):
    with store.claim(sys.argv[2], 0, duration=3) as owner:
        print(owner, flush=True)
        os._exit(0)
"""
        proc = subprocess.run([sys.executable, "-B", "-S", "-c", code, self.path, self.run_id],
                              cwd=Path(__file__).resolve().parents[1], check=True, timeout=10,
                              text=True, capture_output=True)
        expired = proc.stdout.strip()
        with patch("pach_harness.store.time.time", return_value=102) as clock:
            self.assertIsNone(self.store.acquire(self.run_id, 0))
            clock.return_value = 103
            with self.assertRaises(RuntimeError):
                self.store.renew(self.run_id, 0, expired)
            with closing(Store(self.path)) as replacement:
                current = replacement.acquire(self.run_id, 0)
                self.assertNotEqual(current, expired)
                self.assertFalse(self.store.release(self.run_id, expired))
                with self.assertRaises(RuntimeError):
                    self.store.commit(self.run_id, 0, {}, {"old": True}, lease=expired)
                replacement.commit(self.run_id, 0, {}, {"won": True}, lease=current)
        self.assertEqual([event["won"] for event in self.store.events(self.run_id)], [True])

    def test_renewal_remains_exclusive_and_one_lease_covers_one_version(self):
        with closing(Store(self.path)) as peer, patch(
                "pach_harness.store.time.time", return_value=10) as clock:
            lease = self.store.acquire(self.run_id, 0, duration=5)
            clock.return_value = 14
            self.store.renew(self.run_id, 0, lease, duration=10)
            clock.return_value = 17
            self.assertIsNone(peer.acquire(self.run_id, 0))
            with self.assertRaises(RuntimeError):
                peer.renew(self.run_id, 0, "foreign")
            self.store.commit(self.run_id, 0, {}, {}, lease=lease)
            for token in (lease, None):
                with self.assertRaises(RuntimeError):
                    self.store.commit(self.run_id, 1, {}, {}, lease=token)
            with self.assertRaises(RuntimeError):
                self.store.require_lease(self.run_id, 1, lease)
            self.assertIsNone(peer.acquire(self.run_id, 0))
            self.assertIsNotNone(peer.acquire(self.run_id, 1))

    def test_abort_does_not_consume_lease_or_publish_work(self):
        with self.store.claim(self.run_id, 0) as owner:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                              BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
                with self.assertRaises(sqlite3.IntegrityError):
                    self.store.commit(self.run_id, 0, {}, {}, lease=owner)
                db.execute("DROP TRIGGER fail_event")
            self.assertEqual(self.store.events(self.run_id), [])
            self.assertEqual(self.store.load(self.run_id)[0], 0)
            self.store.commit(self.run_id, 0, {}, {}, lease=owner)
        self.assertFalse(self.store.release(self.run_id, owner))

    def test_released_or_nonfinite_lease_cannot_block_later_work(self):
        for duration in (True, "30", float("nan"), float("inf"), 10**500):
            with self.assertRaises(ValueError):
                self.store.acquire(self.run_id, 0, duration)
        old = self.store.acquire(self.run_id, 0)
        self.assertTrue(self.store.release(self.run_id, old))
        with self.assertRaises(RuntimeError):
            self.store.renew(self.run_id, 0, old)
        with self.assertRaises(RuntimeError):
            self.store.commit(self.run_id, 0, {}, {}, lease=old)
        self.assertNotEqual(self.store.acquire(self.run_id, 0), old)

    def test_upgrade_respects_live_legacy_lease_and_refuses_future_database(self):
        old = self.path.with_name("old.sqlite")
        with closing(sqlite3.connect(old)) as db:
            db.executescript("""
                CREATE TABLE runs(run_id TEXT PRIMARY KEY, request_key, spec, version, state);
                CREATE TABLE events(run_id, seq, at, payload);
                CREATE TABLE tree_leases(run_id TEXT PRIMARY KEY, holder, expires);
                INSERT INTO runs VALUES ('old','key','{}',2,'{}');
                INSERT INTO tree_leases VALUES ('old','worker',123);
            """)
        with patch("pach_harness.store.time.time", return_value=100), closing(Store(old)) as store:
            self.assertIsNone(store.acquire("old", 2))
            store.require_lease("old", 2, "worker")
            self.assertEqual(store.commit("old", 2, {}, {}, lease="worker"), 3)
        with closing(sqlite3.connect(old)) as db:
            db.execute("PRAGMA user_version=1234")
        with self.assertRaises(ValueError):
            Store(old)
