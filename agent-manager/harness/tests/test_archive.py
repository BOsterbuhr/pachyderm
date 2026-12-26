"""No service or user credentials. All keys and case data are disposable."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.archive import ArchiveError, _public, _review, export_archive, verify_archive
from pach_harness.store import Store
from pach_harness.tree import AgentTree
from pach_harness.tree_fixture import GOAL, TreeFixture


def pilot_fixture(tree, *, shell=True):
    snapshot = deepcopy(tree)
    project = "pam-archive-test"
    source, output = snapshot["artifacts"]
    source.update(project=project, repo="evidence-a1", path="/report.md", id="1"*32, commit="1"*32)
    turn = next(e["seq"] for e in snapshot["events"] if e["tool"] == "pps_run")
    packet = json.dumps(dict(schema=1, actor="a1", run_id=tree["run_id"], turn=turn,
                             source_commit=source["id"], repo=source["repo"], sha256=source["digest"],
                             lines=len(source["content"].splitlines()), words=len(source["content"].split())),
                        sort_keys=True, separators=(",", ":"))
    output.update(project=project, repo="review-notes", path="/task.json", id="2"*32, commit="2"*32,
                  content=packet, digest=sha256(packet.encode()).hexdigest())
    snapshot["jobs"][0].update(project=project, id=output["id"], source_commit=source["id"],
                               input_commit=output["id"], output_commit=output["id"],
                               spec_commit="3"*32, pipeline_version=1, sha256=output["digest"],
                               image="busybox:1.36.1", data_total=1, data_processed=1)
    snapshot.update(mode="pachyderm-pilot", project=project)
    if shell:
        snapshot.update(mode="live-pilot", sandbox_receipts=[])
        for event in snapshot["events"]:
            aid, seq = event["agent_id"], event["seq"]
            agent = next(a for a in snapshot["agents"] if a["id"] == aid)
            agent.update(sandbox_id=f"s-{seq}", sandbox_deleted=True)
            snapshot["sandbox_receipts"].append(dict(
                agent_id=aid, seq=seq, sandbox=f"pam-{seq}", sandbox_id=agent["sandbox_id"],
                image="synthetic", revision=1, step_sha256="4"*64, policy_sha256="5"*64,
                deleted=True, gateway="test", version="test", driver="test", workspace="default"))
    return snapshot


class ArchiveReviewTests(unittest.TestCase):
    """Check unsigned input and signed snapshots with the same semantic verifier."""

    @classmethod
    def setUpClass(cls):
        store = Store(":memory:")
        try:
            cls.snapshot = pilot_fixture(AgentTree.create(store, GOAL, "case").run(TreeFixture()))
        finally:
            store.close()

    def test_one_spec_and_image_for_the_project_revision(self):
        snapshot = deepcopy(self.snapshot)
        # Run the same source twice more, each with a fresh task and job.
        first = snapshot["jobs"][0]
        event = next(e for e in snapshot["events"] if e["tool"] == "pps_run")
        for ident in ("7"*32, "8"*32):
            index = snapshot["events"].index(event) + 1
            event = dict(event, seq=index + 1)
            snapshot["events"].insert(index, event)
            packet = json.loads(snapshot["artifacts"][1]["content"])
            packet["turn"] = event["seq"]
            content = json.dumps(packet, sort_keys=True, separators=(",", ":"))
            digest = sha256(content.encode()).hexdigest()
            snapshot["artifacts"].append(dict(snapshot["artifacts"][1], id=ident, commit=ident,
                                              content=content, digest=digest))
            snapshot["jobs"].append(dict(first, id=ident, input_commit=ident, output_commit=ident,
                                         sha256=digest))
        for i, event in enumerate(snapshot["events"], 1):
            event["seq"] = i
        snapshot.update(mode="pachyderm-pilot")
        self.assertEqual(_review(_public(snapshot))["gaps"], [])
        for update in ({"spec_commit": "a"*32}, {"image": "busybox:other"}):
            with self.subTest(update=update):
                changed = deepcopy(snapshot)
                changed["jobs"][1].update(update)
                with self.assertRaisesRegex(ArchiveError, "Inconsistent PPS"):
                    _review(_public(changed))

    def test_job_cannot_precede_its_owners_source_write(self):
        snapshot = deepcopy(self.snapshot)
        write = next(e for e in snapshot["events"] if e["tool"] == "pfs_put")
        read = next(e for e in snapshot["events"] if e["tool"] == "pfs_get")
        for key in ("tool", "kind", "summary", "detail"):
            write[key], read[key] = read[key], write[key]
        with self.assertRaisesRegex(ArchiveError, "prior PFS"):
            _review(_public(snapshot))

    def test_unknown_or_incompatible_event(self):
        for changes in ({"tool": "unknown"}, {"kind": "unknown"}, {"kind": "pfs"}):
            with self.subTest(changes=changes):
                snapshot = deepcopy(self.snapshot)
                wait = next(e for e in snapshot["events"] if e["tool"] == "wait_agent")
                wait.update(changes)
                with self.assertRaisesRegex(ArchiveError, "tool or event kind"):
                    _review(_public(snapshot))

    def test_sandbox_identity_and_configuration(self):
        for update in ({"gateway": "other"}, {"driver": "other"}, {"policy_sha256": "6"*64},
                       {"image": "other"}, {"version": "other"}, {"workspace": "other"},
                       {"sandbox_id": "s-1"}):
            with self.subTest(update=update):
                snapshot = deepcopy(self.snapshot)
                snapshot["sandbox_receipts"][1].update(update)
                with self.assertRaisesRegex(ArchiveError, "sandbox"):
                    _review(_public(snapshot))


@unittest.skipUnless(shutil.which("openssl"), "Archive tests need openssl or LibreSSL")
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bundle = self.root / "case"
        self.env = {"HOME": str(self.root), "PATH": os.environ["PATH"], "OPENSSL_CONF": os.devnull}
        self.signer, self.trust = self.keys("signer")
        self.db = self.root / "source.sqlite"
        store = Store(self.db)
        try:
            self.tree = AgentTree.create(store, GOAL, "test").run(TreeFixture())
        finally:
            store.close()

    def keys(self, name):
        key, trust = self.root / (name + ".pem"), self.root / (name + ".pub")
        for command in (["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key],
                        ["pkey", "-in", key, "-pubout", "-out", trust]):
            subprocess.run(["openssl", *command], env=self.env, check=True,
                           capture_output=True, timeout=10)
        return key, trust

    def cli(self, *args, status=0):
        cmd = [sys.executable, "-B", "-m", "pach_harness.archive", *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=self.env)
        self.assertEqual(proc.returncode, status, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def export(self, snapshot):
        return export_archive(snapshot, self.bundle, signing_key=self.signer)

    def verify(self):
        return verify_archive(self.bundle, trusted_key=self.trust)

    def test_offline_restore_without_database_signer_or_source(self):
        source, console = self.root / "run.json", self.root / "review.html"
        source.write_text(json.dumps(self.tree))
        self.cli("export", source, self.bundle, "--signing-key", self.signer)
        restored = self.root / "restored"
        shutil.copytree(self.bundle, restored)
        shutil.rmtree(self.bundle)
        for p in (self.db, self.signer, source):
            p.unlink()
        with patch("sqlite3.connect", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError):
            result = verify_archive(restored, trusted_key=self.trust)
        self.assertEqual(result["snapshot"], self.tree)
        self.assertEqual(result["target_effect"], "unknown")
        report = self.cli("verify", restored, "--trusted-key", self.trust, "--console", console)
        self.assertEqual(report["integrity"], "verified")
        self.assertEqual(report["completeness"], "complete")
        self.assertNotIn("snapshot", report)
        self.assertIn("Evidence complete", console.read_text())
        self.assertEqual(console.stat().st_mode & 0o077, 0)
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in restored.iterdir()))
        self.assertIn(self.tree["artifacts"][0]["digest"], console.read_text())
        self.assertFalse(self.db.exists())

    def test_tampering_and_missing_file_disable_reconstruction(self):
        self.export(self.tree)
        for path in self.bundle.iterdir():
            with self.subTest(name=path.name):
                original = path.read_bytes()
                path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                with self.assertRaises(ArchiveError):
                    self.verify()
                path.unlink()
                with self.assertRaisesRegex(ArchiveError, "Missing archive file"):
                    self.verify()
                path.write_bytes(original)
        (self.bundle / "snapshot.json").unlink()
        page = self.root / "bad.html"
        result = self.cli("verify", self.bundle, "--trusted-key", self.trust, "--console", page, status=2)
        self.assertEqual(result["completeness"], "unknown")
        self.assertFalse(page.exists())

    def test_external_trust_and_exact_inventory(self):
        self.export(self.tree)
        with self.assertRaises(FileExistsError):
            self.export(self.tree)
        _, wrong_key = self.keys("other")
        with self.assertRaises(ArchiveError):
            verify_archive(self.bundle, trusted_key=wrong_key)
        with self.assertRaisesRegex(ArchiveError, "separate"):
            verify_archive(self.bundle, trusted_key=self.bundle / "manifest.sig")
        rogue = self.bundle / "trusted.pem"
        rogue.write_bytes(wrong_key.read_bytes())
        with self.assertRaisesRegex(ArchiveError, "Unexpected archive entry"):
            self.verify()
        rogue.unlink()
        file = self.bundle / "snapshot.json"
        external = self.root / "external"
        file.rename(external)
        file.symlink_to(external)
        with self.assertRaises((ArchiveError, OSError)):
            self.verify()

    def test_coverage_gaps_do_not_imply_a_bad_signature(self):
        self.tree["events"].pop(2)
        self.tree["jobs"].clear()
        self.export(self.tree)
        page = self.root / "incomplete.html"
        result = self.cli("verify", self.bundle, "--trusted-key", self.trust, "--console", page, status=1)
        self.assertEqual(result["integrity"], "verified")
        self.assertEqual(result["completeness"], "incomplete")
        self.assertIn("a1 has a PPS receipt gap", result["gaps"])
        self.assertIn("Missing events before 4", result["gaps"])
        self.assertIn("Evidence incomplete", page.read_text())
        self.assertIn("a1 has a PPS receipt gap", page.read_text())

    def test_invalid_owner_parent_time_or_digest_is_rejected(self):
        for table, index, fields in [
                ("agents", 1, {"parent_id": "a2"}), ("agents", 2, {"depth": 3}),
                ("events", 1, {"seq": 1}), ("events", 1, {"at": "1999-01-01T00:00:00Z"}),
                ("events", 0, {"agent_id": "a11"}), ("jobs", 0, {"agent_id": "a2"}),
                ("artifacts", 0, {"agent_id": "a2"}), ("artifacts", 0, {"path": "/../bad"}),
                ("artifacts", 0, {"digest": "f"*64}), ("artifacts", 1, {"id": "c1"})]:
            with self.subTest(table=table, fields=fields):
                snapshot = deepcopy(self.tree)
                snapshot[table][index].update(fields)
                with self.assertRaises(ArchiveError):
                    self.export(snapshot)
                self.assertFalse(self.bundle.exists())

    def test_reviewer_rechecks_signed_tree_even_if_exporter_skipped_validation(self):
        self.tree["agents"][1].update(parent_id="a2")
        with patch("pach_harness.archive._review", return_value={}):
            self.export(self.tree)
        with self.assertRaisesRegex(ArchiveError, "parent"):
            self.verify()

    def test_public_projection_and_credentials(self):
        snapshot = pilot_fixture(self.tree)
        snapshot["events"][0]["args"] = snapshot["model"] = "private-fixture"
        snapshot["sandbox_receipts"][0].update(endpoint="private-fixture", result="private-fixture")
        snapshot["agents"][0]["task"] = "password=fixture"
        with self.assertRaisesRegex(ArchiveError, "sensitive"):
            self.export(snapshot)
        snapshot["agents"][0]["task"] = GOAL
        self.export(snapshot)
        self.assertNotIn(b"private-fixture", (self.bundle / "snapshot.json").read_bytes())
        self.assertEqual(self.verify()["completeness"], "complete")

    def test_pilot_project_job_and_sandbox_bindings(self):
        for table, changes in [("jobs", {"project": "other"}), ("jobs", {"pipeline_version": True}),
                               ("jobs", {"input_commit": "7"*32}), ("jobs", {"sha256": "8"*64}),
                               ("artifacts", {"repo": "evidence-a2"}),
                               ("sandbox_receipts", {"agent_id": "a2"}),
                               ("sandbox_receipts", {"sandbox_id": "s-2"})]:
            with self.subTest(table=table, changes=changes):
                snapshot = pilot_fixture(self.tree)
                snapshot[table][0].update(changes)
                with self.assertRaises(ArchiveError):
                    self.export(snapshot)
        snapshot = pilot_fixture(self.tree, shell=False)
        substituted = dict(snapshot, run_id="other-run")
        with self.assertRaisesRegex(ArchiveError, "Task packet mismatch"):
            self.export(substituted)
        self.export(snapshot)
        self.assertEqual(self.verify()["snapshot"], snapshot)
        self.assertEqual(self.verify()["gaps"], [])

    def test_missing_pilot_evidence_stays_visible(self):
        snapshot = pilot_fixture(self.tree)
        snapshot["sandbox_receipts"].pop(0)
        snapshot["sandbox_receipts"][0]["deleted"] = False
        del snapshot["jobs"][0]["spec_commit"]
        self.export(snapshot)
        gaps = self.verify()["gaps"]
        self.assertIn("Missing sandbox receipt at 1", gaps)
        self.assertIn("Missing sandbox or deletion receipt at 2", gaps)
        self.assertIn("a1 has an incomplete PPS receipt", gaps)

    def test_bounded_inputs(self):
        source = self.root / "oversized.json"
        for data in (b" " * ((1 << 20) + 1), b'{"goal":"a","goal":"b"}'):
            source.write_bytes(data)
            self.cli("export", source, self.bundle, "--signing-key", self.signer, status=2)
            self.assertFalse(self.bundle.exists())
        text = "é" * 8193
        self.tree["artifacts"][0].update(content=text, digest=sha256(text.encode()).hexdigest())
        with self.assertRaisesRegex(ArchiveError, "budget"):
            self.export(self.tree)
        text = "x" * 16384
        self.tree["artifacts"] = [dict(self.tree["artifacts"][0], id=f"f{i}", content=text,
                                      digest=sha256(text.encode()).hexdigest()) for i in range(5)]
        with self.assertRaisesRegex(ArchiveError, "budget"):
            self.export(self.tree)
