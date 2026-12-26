import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pach_harness import restore_check as check


class RestoreTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        source = self.root / "source"
        source.mkdir()
        self.witness = check._prepare(source, self.root)
        self.restored = self.root / "restored"
        check._copy_set(self.root / "after", self.restored)

    def test_missing_or_foreign_witness_is_rejected(self):
        for invalid in (None, {}, replace(self.witness, fingerprints=()),
                        replace(self.witness, revoked="0" * 64), replace(self.witness, ledger="foreign"),
                        replace(self.witness, delivery="foreign"), replace(self.witness, run="foreign")):
            with self.assertRaises(check.RestoreRejected):
                check._verify(self.restored, invalid)

    def test_one_stale_database_blocks_the_entire_set(self):
        for domain in ("grants", "dispatch", "queue", "calls"):
            with self.subTest(domain=domain):
                path = self.restored / f"{domain}.sqlite"
                shutil.copyfile(self.root / "before" / path.name, path)
                with self.assertRaises(check.RestoreRejected) as rejected:
                    check._verify(self.restored, self.witness)
                self.assertEqual(rejected.exception.domains, (domain,))
                shutil.copyfile(self.root / "after" / path.name, path)
        check._verify(self.restored, self.witness)

    def test_old_backup_cannot_attest_its_own_freshness(self):
        stale = self.root / "stale"
        check._copy_set(self.root / "before", stale)
        fingerprints = []
        for domain in check._DOMAINS:
            with check._read(stale, domain) as db:
                fingerprints.append(check._fingerprint(db))
        with check._read(stale, "grants") as db:
            self.assertEqual(db.execute("SELECT state FROM grants").fetchall(),
                             [("approved",), ("approved",)])
        with check._read(stale, "dispatch") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dispatch_outbox").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM dispatch_claims").fetchone(), (0,))
        # Even matching file contents do not supersede the controller's later acknowledgments.
        with self.assertRaises(check.RestoreRejected) as rejected:
            check._verify(stale, replace(self.witness, fingerprints=tuple(fingerprints)))
        self.assertEqual(rejected.exception.domains, ("grants", "dispatch", "queue", "calls"))

    def test_same_sequence_different_content_is_rejected(self):
        path = self.restored / "calls.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE call_events SET actor='replacement'")
            self.assertEqual(db.execute("SELECT max(seq) FROM call_events").fetchone()[0], 2)
        with self.assertRaises(check.RestoreRejected) as rejected:
            check._verify(self.restored, self.witness)
        self.assertEqual(rejected.exception.domains, ("calls",))

    def test_unavailable_and_corrupt_copies_are_never_reinitialized(self):
        missing = self.restored / "dispatch.sqlite"
        missing.unlink()
        (self.restored / "queue.sqlite").write_bytes(b"truncated")
        with self.assertRaises(check.RestoreRejected) as rejected:
            check._verify(self.restored, self.witness)
        self.assertEqual(rejected.exception.domains, ("dispatch", "queue"))
        self.assertFalse(missing.exists())

    def test_verification_cannot_start_dispatch_or_modify_recovered_files(self):
        def files():
            return {path.name: path.read_bytes() for path in self.restored.iterdir()}
        before = files()
        with (patch.object(check, "DispatchStore", side_effect=AssertionError),
              patch.object(check, "SimulatedGrants", side_effect=AssertionError),
              patch.object(check, "Store", side_effect=AssertionError),
              patch.object(check, "Journal", side_effect=AssertionError)):
            check._verify(self.restored, self.witness)
        with check._read(self.restored, "dispatch") as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE dispatch_ledger SET generation=generation+1")
        self.assertEqual(files(), before)


class RehearsalTests(unittest.TestCase):
    def test_rehearsal_stays_local_holds_staging_and_removes_fixtures(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            with patch("socket.socket", side_effect=AssertionError), patch(
                    "subprocess.Popen", side_effect=AssertionError):
                result = check.rehearse()
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(result["stale_restore"], "rejected")
        self.assertEqual(result["current_restore"], "verified_read_only")
        self.assertEqual(result["decision"], "HOLD")
        self.assertIs(result["staging_enabled"], False)
        self.assertEqual(result["unknown_attempts"], 1)
        self.assertEqual(result["external_writes"], 0)
