"""Private child report reservations. No native clients, tokens or cluster."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from pach_harness.child_handles import ChildHandles
from pach_harness.native_identity import Principal
from pach_harness.report_policy import prepare_report


TENANT = "synthetic"
PROJECT = "pam-tree-1234567890"
RUN = "fa" * 16
COMMIT = "0123456789ab4def8123456789abcdef"
BODY = "Synthetic quota report · 400m\n".encode()


def robot(n):
    return f"robot:pam-check-{n:024x}"


ACTORS = {"a1": (robot(1), None), "a4": (robot(4), "a1"), "a6": (robot(6), "a1")}


def caller(actor):
    name = robot(int(actor[1:]))
    return Principal(name, TENANT, PROJECT, "manager" if actor == "a1" else "worker", name)


class ChildHandleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "handles.db"
        self.options = dict(tenant=TENANT, project=PROJECT, run_id=RUN,
                            actors=ACTORS.copy(), budget=len(BODY) * 2)

    def open(self, initialize=False, **overrides):
        return ChildHandles(self.path, initialize=initialize, **(self.options | overrides))

    def publish(self, db, owner="a4"):
        row = db.reserve(caller(owner), owner, BODY)
        return db.confirm(caller(owner), owner, row["handle_id"], COMMIT, BODY)

    def test_exact_receipt_after_restart_and_idempotent_retries(self):
        owner = caller("a4")
        db = self.open(True)
        self.assertEqual((db.tenant, db.project, db.run_id), (TENANT, PROJECT, RUN))
        first = db.reserve(owner, "a4", BODY)
        handle = first["handle_id"]
        self.assertRegex(handle, "^[0-9a-f]{32}$")
        base = dict(owner="a4", handle_id=handle, repo="evidence-a4", path="/report.md",
                    sha256=sha256(BODY).hexdigest(), size=len(BODY))
        self.assertEqual(first, dict(base, new=True, commit=None, state="pending"))
        self.assertEqual(self.open().reserve(owner, "a4", BODY), dict(first, new=False))
        verified = dict(base, state="verified", commit=COMMIT)
        self.assertEqual(db.confirm(owner, "a4", handle, COMMIT, BODY), verified)
        self.assertEqual(self.open().confirm(owner, "a4", handle, COMMIT, BODY), verified)
        self.assertEqual(self.open().reserve(owner, "a4", BODY), dict(verified, new=False))
        for actor in ("a1", "a4"):
            self.assertEqual(self.open().resolve(caller(actor), actor, handle), verified)
        self.assertEqual(self.open().usage(), len(BODY))
        self.assertNotIn(BODY, self.path.read_bytes())

    def test_unconfirmed_upload_never_frees_quota_or_resolves(self):
        self.options["budget"] = len(BODY)
        first = self.open(True).reserve(caller("a4"), "a4", BODY)
        db = self.open()
        for actor in ("a1", "a4"):
            with self.assertRaisesRegex(ValueError, "upload_unverified"):
                db.resolve(caller(actor), actor, first["handle_id"])
        with self.assertRaises(PermissionError):
            db.resolve(caller("a6"), "a6", first["handle_id"])
        with self.assertRaisesRegex(ValueError, "budget_exhausted"):
            db.reserve(caller("a6"), "a6", b"x")
        with self.assertRaisesRegex(ValueError, "report_conflict"):
            db.reserve(caller("a4"), "a4", BODY.replace(b"400", b"600"))
        self.assertEqual(db.usage(), len(BODY))

    def test_receipt_is_immutable_and_rejects_substituted_readback(self):
        db = self.open(True)
        name = caller("a4")
        h = db.reserve(name, "a4", BODY)["handle_id"]
        for commit, raw in (("master", BODY), ("1"*33, BODY), (COMMIT, BODY[:-1]),
                            (COMMIT, BODY.replace(b"400", b"600"))):
            with self.assertRaises(ValueError):
                db.confirm(name, "a4", h, commit, raw)
        with self.assertRaises(PermissionError):
            db.confirm(caller("a1"), "a1", h, COMMIT, BODY)
        db.confirm(name, "a4", h, COMMIT, BODY)
        with self.assertRaisesRegex(ValueError, "receipt_conflict"):
            self.open().confirm(name, "a4", h, "b"*32, BODY)
        self.assertEqual(db.resolve(name, "a4", h)["commit"], COMMIT)

    def test_exact_caller_even_on_cached_retries(self):
        db = self.open(True)
        h = self.publish(db)["handle_id"]
        owner = caller("a4")
        for invalid in (None, vars(owner), caller("a6"), caller("a1"),
                        replace(owner, subject=robot(6)), replace(owner, principal=robot(6)),
                        replace(owner, role="manager"), replace(owner, tenant="foreign"),
                        replace(owner, project="pam-tree-0000000000")):
            with self.assertRaises(PermissionError):
                db.reserve(invalid, "a4", BODY)
            with self.assertRaises(PermissionError):
                db.confirm(invalid, "a4", h, COMMIT, BODY)
            with self.assertRaises(PermissionError):
                db.resolve(invalid, "a4", h)

    def test_parent_chain_excludes_siblings_descendants_and_foreign_handles(self):
        self.options["actors"]["a10"] = (robot(10), "a4")
        db = self.open(True)
        leaf = self.publish(db, "a10")
        parent = self.publish(db)
        for actor in ("a1", "a4", "a10"):
            self.assertEqual(db.resolve(caller(actor), actor, leaf["handle_id"]), leaf)
        for actor, h in (("a6", leaf["handle_id"]), ("a10", parent["handle_id"]),
                         ("a6", parent["handle_id"]), ("a1", "1"*32), ("a1", "../master")):
            with self.assertRaises(PermissionError):
                db.resolve(caller(actor), actor, h)
        self.assertEqual(db.usage(), 2 * len(BODY))

    def test_no_cycles_aliases_or_too_deep_assignments(self):
        for bad in ({"a1": (robot(1), "a4")}, {"a4": (robot(6), "a1")},
                    {"a4": (robot(4), "a2")}, {"a4": (robot(4), None)},
                    {"a4": (robot(4), "a6"), "a6": (robot(6), "a4")},
                    {"a4": ("user:person@example.org", "a1")}, {"a11": (robot(11), "a4")},
                    {"a2": (robot(2), "a4"), "a3": (robot(3), "a2"), "a5": (robot(5), "a3")}):
            with self.assertRaises(ValueError):
                self.open(True, actors=ACTORS | bad)
            self.assertFalse(self.path.exists())

    def test_scope_graph_and_budget_cannot_change_on_reopen(self):
        db = self.open(True)
        self.publish(db)
        for change in (dict(tenant="other"), dict(project="pam-tree-0000000000"),
                       dict(run_id="1"*32), dict(budget=65536),
                       dict(actors=ACTORS | {"a4": (robot(5), "a1")}),
                       dict(actors=ACTORS | {"a6": (robot(6), "a4")})):
            with self.assertRaises(ValueError):
                self.open(**change)
        self.assertEqual(self.open().usage(), len(BODY))

    def test_reports_match_native_byte_and_text_limits(self):
        db = self.open(True)
        for bad in (b"a"*16385, b"\x00", b"\xff", b" \n", b"Bearer sample", b"token=sample", "text"):
            with self.assertRaisesRegex(ValueError, "invalid_report"):
                db.reserve(caller("a4"), "a4", bad)
        self.assertEqual(db.usage(), 0)

    def test_projected_reports_charge_only_exact_public_bytes(self):
        note = "Synthetic annotation 469031"
        public = prepare_report(dict(free_m=400, private_note=note))
        self.options["budget"] = len(public)
        owner = caller("a6")
        first = self.open(True).reserve(owner, "a6", public)
        self.assertEqual(first["sha256"], sha256(public).hexdigest())
        self.assertEqual(first["size"], len(public))
        retry = prepare_report(dict(private_note="different", free_m=400))
        self.assertEqual(self.open().reserve(owner, "a6", retry), dict(first, new=False))
        with self.assertRaisesRegex(ValueError, "report_conflict"):
            self.open().reserve(owner, "a6", prepare_report(dict(free_m=600)))
        handle = first["handle_id"]
        with self.assertRaisesRegex(ValueError, "invalid_report"):
            self.open().confirm(owner, "a6", handle, COMMIT, public + note.encode())
        with self.assertRaisesRegex(ValueError, "upload_unverified"):
            self.open().resolve(caller("a1"), "a1", handle)
        receipt = self.open().confirm(owner, "a6", handle, COMMIT, retry)
        self.assertEqual(self.open().resolve(caller("a1"), "a1", handle), receipt)
        self.assertEqual(self.open().usage(), len(public))
        for data in (public, note.encode(), sha256(note.encode()).hexdigest().encode()):
            self.assertNotIn(data, self.path.read_bytes())

    def test_raw_report_cannot_bypass_projection(self):
        db = self.open(True)
        for body in (b"a1"*16, b"Cookie: session=fake", b"Authorization: Basic fake",
                     b"-----BEGIN PRIVATE KEY-----", b"synthetic://user:pass@host",
                     b"# Plain looking draft", b"<script>ignored</script>",
                     b"![x](https://example.invalid)", b"../../status", BODY + b"!",
                     BODY.replace(b"400", b"0400"), BODY.replace(b"\n", b"\r\n"),
                     BODY.replace(b"400", "4\u200b00".encode()), bytearray(BODY)):
            with self.assertRaisesRegex(ValueError, "^invalid_report$"):
                db.reserve(caller("a4"), "a4", body)
        self.assertEqual(self.open().usage(), 0)

    def test_reopen_upgrades_only_reviewed_v1_handles_in_place(self):
        db = self.open(True)
        receipt = self.publish(db)
        pending = db.reserve(caller("a6"), "a6", BODY)
        with closing(sqlite3.connect(self.path)) as sql:
            self.assertEqual(sql.execute("PRAGMA user_version").fetchone(), (2,))
            sql.execute("PRAGMA user_version=1")
            with self.assertRaisesRegex(ValueError, "invalid_handle_ledger"):
                db.usage()
            with self.assertRaises(ValueError):
                self.open(run_id="a"*32)
            self.assertEqual(sql.execute("PRAGMA user_version").fetchone(), (1,))
            upgraded = self.open()
            self.assertEqual(sql.execute("PRAGMA user_version").fetchone(), (2,))
        self.assertEqual(upgraded.resolve(caller("a1"), "a1", receipt["handle_id"]), receipt)
        self.assertEqual(upgraded.reserve(caller("a6"), "a6", BODY), dict(pending, new=False))
        self.assertEqual(upgraded.usage(), 2 * len(BODY))

    def test_old_unreviewed_reservations_block_even_already_open_readers(self):
        db = self.open(True)
        handle = "9" * 32
        unsafe = b"unreviewed old report"
        with closing(sqlite3.connect(self.path)) as sql:
            with sql:
                sql.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?)",
                            ("a4", handle, "evidence-a4", "/report.md", len(unsafe),
                             sha256(unsafe).hexdigest()))
            with self.assertRaisesRegex(ValueError, "invalid_handle_ledger"):
                db.usage()
            sql.execute("PRAGMA user_version=1")
            with self.assertRaisesRegex(ValueError, "invalid_handle_ledger"):
                self.open()
            self.assertEqual(sql.execute("PRAGMA user_version").fetchone(), (1,))
            with sql:
                sql.execute("INSERT INTO receipts VALUES (?,?)", (handle, COMMIT))
        with self.assertRaisesRegex(ValueError, "invalid_handle_ledger"):
            db.resolve(caller("a1"), "a1", handle)
        with self.assertRaisesRegex(ValueError, "invalid_handle_ledger"):
            self.open()

    def race(self, actors):
        self.options["budget"] = len(BODY)
        writers = [self.open(True), self.open()]
        barrier = Barrier(2)

        def submit(index):
            owner = actors[index]
            barrier.wait(timeout=5)
            try:
                return writers[index].reserve(caller(owner), owner, BODY)
            except ValueError as exc:
                return str(exc)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertEqual(self.open().usage(), len(BODY))
        return results

    def test_concurrent_retries_have_one_publisher(self):
        pair = self.race(["a4", "a4"])
        self.assertEqual({r["new"] for r in pair}, {False, True})
        self.assertEqual(pair[0]["handle_id"], pair[1]["handle_id"])

    def test_concurrent_children_share_the_last_available_bytes(self):
        pair = self.race(["a4", "a6"])
        self.assertEqual(pair.count("budget_exhausted"), 1)
        self.assertTrue(next(r for r in pair if type(r) is dict)["new"])

    def test_records_cannot_be_rewritten_or_deleted(self):
        db = self.open(True)
        self.publish(db)
        with closing(sqlite3.connect(self.path)) as sql:
            for table in ("manifest", "reservations", "receipts"):
                for query in (f"DELETE FROM {table}", f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"):
                    with self.assertRaises(sqlite3.IntegrityError), sql:
                        sql.execute(query)
            with self.assertRaises(sqlite3.IntegrityError), sql:
                sql.execute("UPDATE reservations SET size=1")
            with self.assertRaises(sqlite3.IntegrityError), sql:
                sql.execute("UPDATE receipts SET commit_id='master'")
        self.assertEqual(db.usage(), len(BODY))

    def test_private_file_only_and_no_implicit_recreation(self):
        with self.assertRaises(FileNotFoundError):
            self.open()
        db = self.open(True)
        with self.assertRaises(FileExistsError):
            self.open(True)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            db.usage()
        self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path)) as sql:
            sql.execute("PRAGMA user_version=3")
        with self.assertRaises(ValueError):
            self.open()
        self.path.rename(self.root / "lost.db")
        with self.assertRaises(FileNotFoundError):
            db.usage()
        self.assertFalse(self.path.exists())
