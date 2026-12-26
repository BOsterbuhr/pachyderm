"""Local B24 suspension exercises. Only synthetic callbacks run here."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import Mock

from pach_harness.grants import Principal, Scale, SimulatedGrants


class GrantSuspensionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "action.sqlite"
        self.roles = {Principal("shop", "fixture", role): role
                      for role in ("requester", "approver", "writer", "controller", "auditor")}
        self.requester, self.approver, self.writer, self.controller, self.auditor = self.roles
        self.book = self.open()

    def open(self):
        return SimulatedGrants(self.path, "shop", "fixture", self.roles, clock=lambda: 1000)

    def propose(self, run, call="one", *, approved=False):
        digest = self.book.propose(self.requester, run, call, Scale())
        if approved:
            self.book.approve(self.approver, digest)
        return digest

    def tree(self):
        for parent, child in (("root", "child"), ("child", "leaf"), ("root", "sibling")):
            self.book.bind_child(self.controller, parent, child)

    def resume(self, run):
        hold = self.book.local_hold(self.controller, run)
        self.assertIsNotNone(hold)
        return self.book.suspend(self.controller, run, False, expected_hold=hold)

    def test_immutable_controller_binding_and_no_adoption(self):
        self.tree()
        self.open().bind_child(self.controller, "root", "child")
        self.propose("independent")
        for parent, child in (("other", "independent"), ("other", "child"), ("leaf", "root")):
            with self.assertRaises(PermissionError):
                self.book.bind_child(self.controller, parent, child)
        for user in (self.requester, replace(self.controller, tenant="foreign"),
                     replace(self.controller, issuer="foreign")):
            self.roles.setdefault(user, "controller")
            with self.assertRaises(PermissionError):
                self.book.bind_child(user, "root", "new")
            with self.assertRaises(PermissionError):
                self.book.suspend(user, "root")
        for bad in ("root", "", None, " ", "x" * 129, "child\n"):
            with self.assertRaises(ValueError):
                self.book.bind_child(self.controller, "root", bad)
        with closing(sqlite3.connect(self.path)) as db, db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE runs SET parent='sibling' WHERE run='child'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM runs WHERE run='leaf'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT OR REPLACE INTO runs(run,parent) VALUES ('leaf','sibling')")
        self.roles.pop(self.controller)
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "root", "new")

    def test_cached_controller_rechecks_the_ledger_scope_on_every_connection(self):
        swapped = self.path.with_name("foreign.sqlite")
        foreign = SimulatedGrants(swapped, "other", "fixture", {})
        swapped.replace(self.path)
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "parent", "child")
        with self.assertRaises(PermissionError):
            self.book.suspend(self.controller, "parent")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT tenant,issuer FROM authority").fetchone(), foreign.scope)
            self.assertEqual(db.execute("SELECT run FROM runs").fetchall(), [])

    def test_subtree_revocation_persists_and_needs_a_new_call_and_approval(self):
        self.tree()
        parent, sibling, unrelated = (self.propose(run, approved=True)
                                      for run in ("root", "sibling", "independent"))
        pending = self.propose("child")
        approved = self.propose("leaf", approved=True)
        self.assertEqual(self.book.suspend(self.controller, "child"), [])
        self.book = self.open()
        for digest in (pending, approved):
            self.assertEqual(self.book.inspect(self.auditor, digest)["state"], "revoked")
        for digest in (parent, sibling, unrelated):
            self.assertEqual(self.book.inspect(self.auditor, digest)["state"], "approved")
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "leaf", "new")
        for run in ("child", "leaf"):
            with self.assertRaises(PermissionError):
                self.propose(run, "blocked")
        self.resume("child")
        self.assertEqual(self.propose("child"), pending)
        self.assertEqual(self.propose("leaf"), approved)
        for digest in (pending, approved):
            with self.assertRaises(PermissionError):
                self.book.approve(self.approver, digest)
        fresh = self.propose("leaf", "fresh")
        send = Mock(return_value=200)
        for digest in (approved, fresh):
            with self.assertRaises(PermissionError):
                self.book.dispatch(self.writer, digest, Scale(), send)
        send.assert_not_called()
        self.book.approve(self.approver, fresh)
        self.book.dispatch(self.writer, fresh, Scale(), send)
        send.assert_called_once()

    def test_holds_are_local_and_inherited_after_restart(self):
        self.tree()
        self.book.suspend(self.controller, "root")
        self.book.suspend(self.controller, "child")
        self.assertIsNone(self.book.local_hold(self.controller, "leaf"))
        with self.assertRaises(PermissionError):
            self.book.suspend(self.controller, "leaf", False)
        self.book = self.open()
        with self.assertRaises(PermissionError):
            self.propose("leaf")
        self.resume("root")
        self.propose("sibling")
        self.propose("root")
        for run in ("child", "leaf"):
            with self.assertRaises(PermissionError):
                self.propose(run)
        self.resume("child")
        self.propose("leaf")
        self.book.suspend(self.controller, "child")
        self.book.suspend(self.controller, "root")
        self.resume("child")
        with self.assertRaises(PermissionError):
            self.propose("child")
        self.resume("root")
        self.propose("child")

    def test_stale_releases_cannot_clear_new_or_independent_holds(self):
        self.tree()
        with self.assertRaises(PermissionError):
            self.book.local_hold(self.controller, "unknown")
        for run in ("root", "child", "leaf"):
            self.book.suspend(self.controller, run)
            old = self.book.local_hold(self.controller, run)
            self.assertRegex(old, "^[0-9a-f]{32}$")
            self.book = self.open()
            self.book.suspend(self.controller, run)
            self.assertEqual(self.book.local_hold(self.controller, run), old)
            self.book.suspend(self.controller, run, False, expected_hold=old)
            self.assertIsNone(self.book.local_hold(self.controller, run))
            with self.assertRaises(PermissionError):
                self.book.suspend(self.controller, run, False, expected_hold=old)
            self.book.suspend(self.controller, run)
            current = self.book.local_hold(self.controller, run)
            self.assertNotEqual(current, old)
            self.book = self.open()
            for stale in (None, old, True, ""):
                with self.assertRaises(PermissionError):
                    self.book.suspend(self.controller, run, False, expected_hold=stale)
            with self.assertRaises(PermissionError):
                self.book.suspend(self.controller, run, False)
            with self.assertRaises(PermissionError):
                self.book.bind_child(self.controller, "new-root", run)
            with self.assertRaises(PermissionError):
                self.book.local_hold(self.requester, run)
            with self.assertRaises(PermissionError):
                self.book.suspend(self.requester, run, False, expected_hold=current)
            self.assertEqual(self.book.local_hold(self.controller, run), current)
        child = self.book.local_hold(self.controller, "child")
        leaf = self.book.local_hold(self.controller, "leaf")
        with self.assertRaises(PermissionError):
            self.book.suspend(self.controller, "leaf", False, expected_hold=child)
        self.resume("root")
        self.assertEqual(self.book.local_hold(self.controller, "child"), child)
        self.resume("child")
        self.assertEqual(self.book.local_hold(self.controller, "leaf"), leaf)
        with self.assertRaises(PermissionError):
            self.propose("leaf")
        self.book.suspend(self.controller, "leaf", False, expected_hold=leaf)
        self.propose("leaf")

    def test_concurrent_release_of_the_same_hold_succeeds_once(self):
        self.tree()
        self.book.suspend(self.controller, "root")
        hold = self.book.local_hold(self.controller, "root")
        gate = Barrier(2, timeout=5)

        def release():
            book = self.open()
            gate.wait()
            try:
                book.suspend(self.controller, "root", False, expected_hold=hold)
            except PermissionError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(release) for _ in range(2)]
            self.assertCountEqual([call.result(timeout=10) for call in calls], [True, False])
        self.assertIsNone(self.book.local_hold(self.controller, "root"))
        self.propose("child")

    def test_concurrent_writer_preserves_unknown_and_late_reply(self):
        self.tree()
        digest = self.propose("leaf", approved=True)
        sibling = self.propose("sibling", approved=True)
        entered, release = Event(), Event()
        sent = []

        def callback(attempt, request):
            sent.append(attempt)
            entered.set()
            return 409 if release.wait(10) else None

        with ThreadPoolExecutor(max_workers=1) as executor:
            work = executor.submit(self.book.dispatch, self.writer, digest, Scale(), callback)
            try:
                self.assertTrue(entered.wait(5))
                other = self.open()
                self.assertEqual(other.suspend(self.controller, "child"), sent)
                self.assertIsNone(other.local_hold(self.controller, "sibling"))
                self.assertEqual(other.inspect(self.auditor, sibling)["state"], "approved")
                self.assertIsNone(other.inspect(self.auditor, digest)["reply"])
            finally:
                release.set()
            attempt = work.result(timeout=5)
        self.assertEqual(sent, [attempt])
        self.book = self.open()
        self.assertEqual(self.resume("child"), [attempt])
        row = self.book.inspect(self.auditor, digest)
        self.assertEqual((row["state"], row["attempt"], row["reply"]), ("unknown", attempt, 409))
        send = Mock()
        with self.assertRaises(PermissionError):
            self.book.dispatch(self.writer, sibling, Scale(), send)
        send.assert_not_called()
        self.assertTrue(self.book.observe_settled(self.auditor, digest, attempt, Scale(), 409))
        self.assertEqual(self.book.inspect(self.auditor, sibling)["state"], "revoked")
        self.assertEqual(self.book.suspend(self.controller, "root"), [])

    def test_concurrent_binding_and_suspension_serialize(self):
        self.propose("root")
        gate = Barrier(2, timeout=5)

        def register():
            other = self.open()
            gate.wait()
            try:
                other.bind_child(self.controller, "root", "child")
            except PermissionError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=1) as executor:
            registered = executor.submit(register)
            gate.wait()
            self.book.suspend(self.controller, "root")
            bound = registered.result(timeout=5)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT parent,suspended FROM runs WHERE run='child'").fetchall()
        self.assertEqual(rows, [("root", 1)] if bound else [])

    def test_failure_rolls_back_all_grant_and_run_changes(self):
        self.tree()
        first = self.propose("root")
        second = self.propose("leaf", approved=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_leaf BEFORE UPDATE ON grants
                          WHEN OLD.run='leaf' AND NEW.state='revoked'
                          BEGIN SELECT RAISE(ABORT,'simulated interruption'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated interruption"):
            self.book.suspend(self.controller, "root")
        self.book = self.open()
        self.assertEqual(self.book.inspect(self.auditor, first)["state"], "pending")
        self.assertEqual(self.book.inspect(self.auditor, second)["state"], "approved")
        for run in ("root", "child", "leaf", "sibling"):
            self.propose(run, "control")

    def test_migration_preserves_existing_standalone_grants_and_holds(self):
        digest = self.propose("legacy", approved=True)
        before = self.book.inspect(self.auditor, digest)
        self.book.suspend(self.controller, "paused")
        # Reproduce the original two-column table with real grant records.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE runs RENAME TO upgraded")
            db.execute("CREATE TABLE runs (run TEXT PRIMARY KEY, suspended INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO runs SELECT run,suspended FROM upgraded")
            db.execute("DROP TABLE upgraded")
        self.book = self.open()
        self.assertEqual(self.book.inspect(self.auditor, digest), before)
        migrated = self.book.local_hold(self.controller, "paused")
        self.assertRegex(migrated, "^[0-9a-f]{32}$")
        self.assertEqual(self.open().local_hold(self.controller, "paused"), migrated)
        with self.assertRaises(PermissionError):
            self.propose("paused")
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "new", "legacy")
        self.book.suspend(self.controller, "paused", False)
        self.propose("paused")
        self.assertEqual(self.open().inspect(self.auditor, digest), before)

    def test_tree_bounds_do_not_cap_unrelated_roots(self):
        for i in range(32):
            self.book.bind_child(self.controller, str(i), str(i + 1))
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "32", "too-deep")
        for i in range(33, 256):
            self.book.bind_child(self.controller, "0", str(i))
        with self.assertRaises(PermissionError):
            self.book.bind_child(self.controller, "0", "too-many")
        self.book.bind_child(self.controller, "unrelated", "too-many")
        self.book.suspend(self.controller, "0")
        with self.assertRaises(PermissionError):
            self.propose("32")
        self.propose("too-many")
