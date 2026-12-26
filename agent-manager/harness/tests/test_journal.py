import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock

from pach_harness.journal import Journal


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "journal.sqlite"
        self.key = ("tenant", "run", "a1", "turn-3", "pfs_put")
        self.args = {"body": "synthetic-private-message", "options": {"x": 1, "y": 2}}

    def test_restart_reuses_receipt_without_exposing_bodies(self):
        receipt = {"commit": "synthetic-private-receipt"}
        callback = Mock(return_value=receipt)
        with closing(Journal(self.path)) as journal:
            self.assertEqual(S_IMODE(self.path.stat().st_mode), 0o600)
            result = journal.invoke(*self.key, self.args, callback)
            self.assertEqual(result, receipt)
            result.clear()
        self.assertNotIn(self.args["body"].encode(), self.path.read_bytes())
        with closing(Journal(self.path)) as journal:
            reordered = {"options": {"y": 2, "x": 1}, "body": self.args["body"]}
            self.assertEqual(journal.invoke(*self.key, reordered, callback), receipt)
            events = journal.events("tenant", "run")
            self.assertEqual(events, journal.events("tenant", "run"))
        callback.assert_called_once_with()
        self.assertEqual([e["status"] for e in events], ["intent", "completed", "cached"])
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])
        self.assertEqual(events[0]["delivery_id"], events[1]["delivery_id"])
        self.assertNotEqual(events[1]["delivery_id"], events[2]["delivery_id"])
        self.assertNotIn(receipt["commit"], json.dumps(events))
        self.assertNotIn(self.args["body"], json.dumps(events))

    def test_identity_conflicts_and_tenant_isolation(self):
        callback = Mock(side_effect=[{"id": 1}, {"id": 2}, {"id": 3}])
        with closing(Journal(self.path)) as journal:
            journal.invoke(*self.key, self.args, callback)
            for actor, tool, args in (("a2", "pfs_put", self.args), ("a1", "pps_run", self.args),
                                      ("a1", "pfs_put", {"body": "different"})):
                with self.assertRaises(ValueError):
                    journal.invoke("tenant", "run", actor, "turn-3", tool, args, callback)
            self.assertEqual(journal.events("other", "run"), [])
            self.assertEqual(journal.events("tenant", "other"), [])
            for n, scope in enumerate([("other", "run"), ("tenant", "other")], 2):
                self.assertEqual(journal.invoke(*scope, *self.key[2:], self.args, callback),
                                 {"id": n})
            self.assertEqual(len(journal.events("tenant", "run")), 2)
        self.assertEqual(callback.call_count, 3)

    def test_private_completions_require_matching_intents_and_exclude_redeliveries(self):
        with closing(Journal(self.path)) as journal:
            journal.invoke(*self.key, self.args, lambda: {"content": "private"})
            journal.invoke(*self.key, self.args, self.fail)
            self.assertEqual(journal._completed("other", "run"), [])
            self.assertEqual(journal._completed("tenant", "other"), [])
            row, = journal._completed("tenant", "run")
            self.assertEqual(json.loads(row["receipt"]), {"content": "private"})
            self.assertNotIn("private", json.dumps(journal.events("tenant", "run")))
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE call_events SET delivery_id='other' WHERE status='intent'")
            with self.assertRaisesRegex(RuntimeError, "matching intent"):
                journal._completed("tenant", "run")

    def test_intent_visible_and_exclusive_during_callback(self):
        started, release = Event(), Event()

        def work():
            started.set()
            if not release.wait(10):
                raise TimeoutError
            return {"commit": "ok"}

        with closing(Journal(self.path)) as first, closing(Journal(self.path)) as second:
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(first.invoke, *self.key, self.args, work)
                try:
                    self.assertTrue(started.wait(5))
                    self.assertEqual(second.events("tenant", "run")[0]["status"], "intent")
                    for journal in (first, second):
                        with self.assertRaisesRegex(RuntimeError, "in flight"):
                            journal.invoke(*self.key, self.args, self.fail)
                finally:
                    release.set()
                self.assertEqual(result.result(), {"commit": "ok"})
            self.assertEqual(second.invoke(*self.key, self.args, self.fail), {"commit": "ok"})

    def test_remote_failure_or_interruption_never_auto_retries(self):
        for n, error in enumerate([TimeoutError("private error"), KeyboardInterrupt()]):
            key = (*self.key[:3], str(n), self.key[4])
            callback = Mock(side_effect=error)
            with closing(Journal(self.path)) as journal:
                with self.assertRaises(RuntimeError if n == 0 else KeyboardInterrupt) as caught:
                    journal.invoke(*key, self.args, callback)
                self.assertNotIn("private error", str(caught.exception))
            with closing(Journal(self.path)) as journal:
                with self.assertRaisesRegex(RuntimeError, "unknown"):
                    journal.invoke(*key, self.args, callback)
                events = journal.events("tenant", "run")
                self.assertEqual(events[-1]["status"], "blocked")
                self.assertNotIn("private error", json.dumps(events))
            callback.assert_called_once_with()

    def test_receipt_commit_failure_leaves_durable_intent(self):
        callback = Mock(return_value={"accepted": True})
        with closing(Journal(self.path)) as journal:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON call_events
                              WHEN NEW.status='completed'
                              BEGIN SELECT RAISE(ABORT, 'receipt failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                journal.invoke(*self.key, self.args, callback)
        with closing(Journal(self.path)) as journal:
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                journal.invoke(*self.key, self.args, callback)
        callback.assert_called_once_with()

    def test_rejects_unsupported_database_and_non_json_arguments(self):
        with closing(Journal(self.path)) as journal:
            for args in ({1: True}, {"x": float("nan")}, {"invalid": object()}):
                with self.assertRaises(ValueError):
                    journal.invoke(*self.key, args, self.fail)
            self.assertEqual(journal.events("tenant", "run"), [])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version = 999")
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            Journal(self.path)
