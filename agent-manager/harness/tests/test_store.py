import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import UUID

from pach_harness.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "runs.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_restart_preserves_checkpoint_and_public_history(self):
        self.assertEqual(S_IMODE(self.path.stat().st_mode), 0o600)
        run = self.store.create("k", {}, {"private": "initial"})
        self.assertEqual(UUID(run).version, 4)
        self.assertEqual(self.store.load(run), (0, {"private": "initial"}))
        self.assertEqual(self.store.events(run), [])
        self.assertEqual(self.store.commit(run, 0, {"private": "next"}, {"step": 1}), 1)
        self.store.close()
        with closing(Store(self.path)) as reopened:
            self.assertEqual(reopened.load(run), (1, {"private": "next"}))
            self.assertEqual(reopened.commit(run, 1, {}, {"step": 2}), 2)
            events = reopened.events(run)
            for event in events:
                self.assertEqual(datetime.fromisoformat(event.pop("at")).utcoffset(), timedelta(0))
            self.assertEqual(events, [{"step": 1, "seq": 1}, {"step": 2, "seq": 2}])

    def test_duplicate_create_across_connections_preserves_progress(self):
        run = self.store.create("k", {"args": {"x": 1, "y": 2}}, {})
        self.store.commit(run, 0, {"done": True}, {"step": "finish"})
        with closing(Store(self.path)) as other:
            spec = {"args": {"y": 2, "x": 1}}
            self.assertEqual(other.create("k", spec, {"reset": True}), run)
            with self.assertRaisesRegex(ValueError, "different spec"):
                other.create("k", {"args": {}}, {})
            self.assertEqual(other.load(run), (1, {"done": True}))
            self.assertEqual(len(other.events(run)), 1)
            separate = other.create("k2", spec, {})
            self.assertNotEqual(run, separate)
            self.assertEqual(other.events(separate), [])

    def test_simultaneous_create_and_stale_writer(self):
        barrier = Barrier(2, timeout=10)

        def write(writer):
            with closing(Store(self.path)) as store:
                barrier.wait()
                run = store.create("shared", {}, {})
                version, _ = store.load(run)
                barrier.wait()
                try:
                    store.commit(run, version, {"writer": writer}, {"winner": writer})
                except RuntimeError as exc:
                    self.assertIn("stale", str(exc))
                    return run, False
                return run, True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, [0, 1]))
        (run, first), (duplicate, second) = results
        self.assertEqual(run, duplicate)
        self.assertNotEqual(first, second)
        winner = 0 if first else 1
        self.assertEqual(self.store.load(run), (1, {"writer": winner}))
        self.assertEqual([e["winner"] for e in self.store.events(run)], [winner])

    def test_event_insert_failure_rolls_back_checkpoint(self):
        run = self.store.create("k", {}, {})
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                          BEGIN SELECT RAISE(ABORT, 'insert failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "insert failed"):
            self.store.commit(run, 0, {"new": True}, {"step": 1})
        self.assertEqual(self.store.load(run), (0, {}))
        self.assertEqual(self.store.events(run), [])

    def test_unknown_run_and_invalid_json(self):
        with self.assertRaises(KeyError):
            self.store.load("missing")
        with self.assertRaises(KeyError):
            self.store.commit("missing", 0, {}, {})
        run = self.store.create("k", {}, {})
        for event in ({"seq": 0}, {"at": "forged"}, {"bad": float("nan")}, {1: True}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.store.commit(run, 0, {}, event)
        with self.assertRaises(ValueError):
            self.store.commit(run, 0, {"bad": object()}, {})
        self.assertEqual(self.store.load(run), (0, {}))
        self.assertEqual(self.store.events(run), [])
