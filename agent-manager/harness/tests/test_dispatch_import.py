"""Cold-file checks and interrupted transaction behavior for the v4 importer."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4

from pach_harness.dispatch_import import DispatchImportError, migrate_dispatch
from pach_harness.dispatch_store import DispatchStore


class DispatchImportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name).resolve() / "dispatch.db"
        self.ledger = uuid4().hex
        self.scope = dict(tenant="alpha", project="pam-import")
        self.binding = dict(self.scope, schema=1, dispatch_id=uuid4().hex,
                            attempt_id=uuid4().hex, input_commit=uuid4().hex,
                            spec_commit=uuid4().hex, packet_sha256="a" * 64)
        with closing(DispatchStore(self.source, ledger_id=self.ledger, initialize=True)) as store:
            store.bind(self.binding)
            self.receipt = store.register(self.binding)
            self.delivery = store.release(self.binding, self.receipt)["delivery_id"]
            store.claim(self.binding, self.receipt["reservation_id"], self.delivery)
        self.source.chmod(0o400)
        self.args = dict(self.scope, ledger_id=self.ledger, sha256=self.digest())
        self.db = MagicMock(autocommit=False)
        self.db.info.transaction_status = 0
        self.cur = self.db.cursor.return_value.__enter__.return_value
        self.cur.fetchone.side_effect = [(1,), (True,), (1,), (uuid4(),)]
        self.cur.rowcount = 1
        self.connect = Mock(return_value=self.db)

    def digest(self):
        return hashlib.sha256(self.source.read_bytes()).hexdigest()

    def run_import(self, **changes):
        return migrate_dispatch(self.source, connect=self.connect, **(self.args | changes))

    def change(self, callback):
        self.source.chmod(0o600)
        with closing(sqlite3.connect(self.source)) as db, db:
            callback(db)
        self.source.chmod(0o400)
        self.args["sha256"] = self.digest()

    def reject_source(self, **changes):
        with self.assertRaises(DispatchImportError):
            self.run_import(**changes)
        self.connect.assert_not_called()

    def test_spent_claim_never_queued_or_executed(self):
        before = self.source.stat()
        self.assertEqual(self.run_import(), dict(dispatches=1, events=4, held=1))
        self.assertEqual(before.st_mtime_ns, self.source.stat().st_mtime_ns)
        self.assertEqual(self.digest(), self.args["sha256"])
        self.assertEqual([self.source], list(self.source.parent.iterdir()))
        self.db.commit.assert_called_once()
        self.db.close.assert_called_once()
        calls = self.cur.execute.call_args_list
        self.assertTrue(any("SET LOCAL ROLE pam_migrator" in c.args[0] for c in calls))
        self.assertFalse(any("dispatch_rpc" in c.args[0] or "pam.lease" in c.args[0] for c in calls))
        ledger, = [c.args[1] for c in calls if "INSERT INTO pam.dispatch_ledgers" in c.args[0]]
        self.assertEqual(ledger[-2:], (UUID(self.ledger), 2))
        status, = [c.args[1] for c in calls if "INSERT INTO pam.outbox" in c.args[0]]
        self.assertEqual(status[2], UUID(self.delivery))
        self.assertEqual(status[5:8], ("in_flight", 1, UUID(self.binding["attempt_id"])))
        events = [c.args[1] for c in calls if "INSERT INTO pam.dispatch_events" in c.args[0]]
        self.assertEqual(events[1][3], UUID(self.receipt["reservation_id"]))
        self.assertEqual(events[2][3], UUID(self.delivery))

    def test_trusted_pins_and_single_scope_required(self):
        for change in (dict(sha256="0" * 64), dict(ledger_id="bad"),
                       dict(ledger_id=uuid4().hex), dict(tenant="beta"), dict(project="other")):
            self.reject_source(**change)
        self.change(lambda db: db.execute("PRAGMA user_version=3"))
        self.reject_source()

    def test_rejects_writable_source_links_and_sidecars(self):
        self.source.chmod(0o600)
        self.reject_source()
        self.source.chmod(0o400)
        for suffix in ("-wal", "-journal", "-shm"):
            extra = Path(str(self.source) + suffix)
            extra.touch()
            self.reject_source()
            extra.unlink()
        link = self.source.with_name("link")
        os.link(self.source, link)
        self.reject_source()
        link.unlink()
        link.symlink_to(self.source)
        self.source = link
        self.reject_source()

    def test_rejects_another_process_holding_a_reserved_lock(self):
        self.source.chmod(0o600)
        code = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("BEGIN IMMEDIATE")
print("locked", flush=True)
sys.stdin.read()
db.rollback()
db.close()
"""
        with subprocess.Popen([sys.executable, "-B", "-S", "-c", code, str(self.source)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline(), b"locked\n")
                self.source.chmod(0o400)
                self.reject_source()
            finally:
                proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)

    def test_rejects_wal_format_without_sidecars(self):
        self.change(lambda db: db.execute("PRAGMA journal_mode=WAL").fetchone())
        self.reject_source()

    def test_rejects_forged_audit_history_even_with_original_triggers(self):
        def forge(db):
            sql, = db.execute("SELECT sql FROM sqlite_master WHERE name='dispatch_events_no_DELETE'").fetchone()
            db.execute("DROP TRIGGER dispatch_events_no_DELETE")
            db.execute("DELETE FROM dispatch_events WHERE state='claimed'")
            db.execute(sql)
        self.change(forge)
        self.reject_source()

    def test_rejects_malformed_schema_and_extra_audit_record(self):
        self.change(lambda db: db.execute("INSERT INTO dispatch_events (tenant, dispatch_id, state) "
                                          "VALUES ('alpha', ?, 'completed')", (self.binding["dispatch_id"],)))
        self.reject_source()
        self.change(lambda db: db.execute("DROP TRIGGER dispatch_events_no_DELETE"))
        self.reject_source()

    def test_refuses_runtime_login_and_existing_target(self):
        for rows in ([None], [(1,), (True,), None]):
            self.cur.fetchone.side_effect = rows
            with self.assertRaises(DispatchImportError):
                self.run_import()
        self.assertFalse(any("INSERT INTO" in c.args[0] for c in self.cur.execute.call_args_list))
        self.assertEqual(self.db.rollback.call_count, 2)
        self.db.commit.assert_not_called()

    def test_failed_last_insert_aborts_whole_migration(self):
        def fail(sql, *args):
            if "INSERT INTO pam.outbox" in sql:
                raise RuntimeError("private database error")
        self.cur.execute.side_effect = fail
        with self.assertRaisesRegex(DispatchImportError, "^Import unconfirmed"):
            self.run_import()
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_source_changed_during_restore(self):
        def touch(sql, *args):
            if "INSERT INTO pam.outbox" in sql:
                self.source.chmod(0o600)
        self.cur.execute.side_effect = touch
        with self.assertRaises(DispatchImportError):
            self.run_import()
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_lost_commit_ack_is_not_retried(self):
        self.db.commit.side_effect = OSError("private connection details")
        with self.assertRaisesRegex(DispatchImportError, "^Import unconfirmed"):
            self.run_import()
        self.connect.assert_called_once()
        self.db.commit.assert_called_once()
        self.db.close.assert_called_once()
