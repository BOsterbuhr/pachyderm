"""Durable replay for the bounded synthetic host cases. No native services."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from pach_harness.event_ledger import EventLedger

if __package__:
    from . import test_event_ingest as fixtures
else:
    import test_event_ingest as fixtures


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "events.db"
        self.fx = fixtures.IngestTests()
        self.fx.fixture()

    def open(self, initialize=False, **overrides):
        return EventLedger(self.path, initialize=initialize, **(self.fx.options | overrides))

    def test_restart_restores_original_arrival_order_and_gaps(self):
        for name in fixtures.PINS:
            self.fx.fixture(name)
            self.path = self.root / (name + ".db")
            ledger = self.open(True)
            for seq in (4, 2, 1, 6):
                self.assertTrue(self.fx.deliver(ledger, seq))
            restored = self.open()
            partial = restored.report()
            self.assertEqual(partial, dict(expected=8, received=[1, 2, 4, 6], gaps=[3, 5, 7, 8],
                                            contiguous_through=2, out_of_order=[2, 4, 6],
                                            completeness="partial", target_effect="unknown"))
            self.assertEqual(self.fx.auth.call_count, 4)
            self.assertFalse(self.fx.deliver(restored, 4))
            for seq in (3, 5, 7, 8):
                self.assertTrue(self.fx.deliver(restored, seq))
            final = self.open().report()
            self.assertEqual(final, dict(partial, received=list(range(1, 9)), gaps=[],
                                         contiguous_through=8, completeness="complete"))
            self.assertEqual(self.fx.auth.call_count, 9)
            with closing(sqlite3.connect(self.path)) as db:
                rows = db.execute("SELECT ordinal,raw FROM deliveries ORDER BY ordinal").fetchall()
            self.assertEqual(rows, list(enumerate(
                [self.fx.wire[s] for s in (4, 2, 1, 6, 3, 5, 7, 8)], 1)))

    def test_retry_reauthenticates_without_persisting_credentials(self):
        token = "synthetic-private-access-value"
        auth = Mock(return_value=self.fx.owner)
        ledger = self.open(True, authenticate=auth)
        self.assertTrue(self.fx.deliver(ledger, 1, key=token))
        restored = self.open(authenticate=auth)
        auth.return_value = self.fx.child
        with self.assertRaises(PermissionError):
            self.fx.deliver(restored, 1, key=token)
        auth.side_effect = RuntimeError(token)
        with self.assertRaisesRegex(PermissionError, "^event_denied$"):
            self.fx.deliver(restored, 2, key=token)
        self.assertEqual(restored.report()["received"], [1])
        self.assertEqual(auth.call_count, 3)
        for file in self.root.iterdir():
            self.assertNotIn(token.encode(), file.read_bytes())

    def test_wire_retry_and_foreign_assignments(self):
        ledger = self.open(True)
        wire = b" " + self.fx.wire[1] + b"\n"
        self.assertTrue(self.fx.deliver(ledger, 1, raw=wire))
        self.assertFalse(self.fx.deliver(self.open(), 1, raw=wire))
        with self.assertRaisesRegex(ValueError, "^conflicting_event$"):
            self.fx.deliver(self.open(), 1)
        with self.assertRaises(ValueError):
            self.fx.deliver(self.open(), 2, raw=self.fx.wire[3])
        with self.assertRaises(PermissionError):
            self.fx.deliver(ledger, 2, key="parent")
        self.assertEqual(ledger.report()["received"], [1])

    def test_manifest_requires_exact_external_order_scope_and_pins(self):
        self.open(True)
        first, *rest = self.fx.steps
        for change in (dict(assignments=[replace(first, sha256="0"*64), *rest]),
                       dict(assignments=[replace(first, producer=self.fx.child), *rest]),
                       dict(assignments=list(reversed(self.fx.steps))),
                       dict(project="other"), dict(tenant="other"), dict(run_id="other"),
                       dict(expected=7, assignments=self.fx.steps[:7])):
            with self.assertRaises(ValueError):
                self.open(**change)
        with closing(sqlite3.connect(self.path)) as db:
            raw, = db.execute("SELECT canonical FROM manifest").fetchone()
            self.assertEqual(fixtures.canonical(json.loads(raw)), raw)
        self.assertEqual(self.open().report()["received"], [])

    def test_two_writers_only_one_acceptance(self):
        writers = [self.open(True), self.open()]
        with ThreadPoolExecutor(4) as pool:
            results = pool.map(lambda i: self.fx.deliver(writers[i % 2], 1), range(12))
            self.assertEqual(sum(results), 1)
        self.assertEqual(self.open().report()["received"], [1])
        self.assertEqual(self.fx.auth.call_count, 12)

    def test_disallow_edits_deletes_and_replace(self):
        ledger = self.open(True)
        self.fx.deliver(ledger, 1)
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("manifest", "deliveries"):
                for query in (f"DELETE FROM {table}", f"UPDATE {table} SET rowid=rowid",
                              f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"):
                    with self.assertRaises(sqlite3.IntegrityError), db:
                        db.execute(query)
        self.assertEqual(ledger.report()["received"], [1])

    def test_tamper_and_tail_loss_fail_replay_even_with_triggers_restored(self):
        for index, (action, statement) in enumerate((
            ("UPDATE", "UPDATE deliveries SET raw=x'00'"),
            ("DELETE", "DELETE FROM deliveries WHERE ordinal=2"),
            ("DELETE", "DELETE FROM deliveries WHERE ordinal=1"),
        )):
            self.path = self.root / f"case-{index}.db"
            ledger = self.open(True)
            self.fx.deliver(ledger, 1)
            self.fx.deliver(ledger, 2)
            trigger = "immutable_deliveries_" + action
            with closing(sqlite3.connect(self.path)) as db, db:
                definition, = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()
                db.execute("DROP TRIGGER " + trigger)
                db.execute(statement)
                db.execute(definition)
            with self.assertRaises(ValueError):
                self.open()
            with self.assertRaises(ValueError):
                ledger.report()

    def test_loss_or_wrong_version_never_creates_a_replacement(self):
        with self.assertRaises(FileNotFoundError):
            self.open()
        self.assertFalse(self.path.exists())
        ledger = self.open(True)
        with self.assertRaises(FileExistsError):
            self.open(True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=2")
        with self.assertRaises(ValueError):
            self.open()
        self.path.rename(self.root / "old.db")
        with self.assertRaises(FileNotFoundError):
            ledger.report()
        self.assertFalse(self.path.exists())
        self.open(True)
        with self.assertRaises(ValueError):
            ledger.report()

    def test_private_owner_and_link_guards(self):
        ledger = self.open(True)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            ledger.report()
        self.path.chmod(0o600)
        linked = self.root / "link"
        linked.hardlink_to(self.path)
        with self.assertRaises(ValueError):
            self.open()
        linked.unlink()
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.open()
