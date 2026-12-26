"""Offline custody exercise with disposable roles and synthetic object versions."""

from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness import archive, custody
from pach_harness.store import Store
from pach_harness.tree import AgentTree
from pach_harness.tree_fixture import GOAL, TreeFixture


@unittest.skipUnless(shutil.which("openssl"), "Custody tests need OpenSSL")
class CustodyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.bundle, self.receipt = self.root / "archive", self.root / "receipt"
        self.record, self.trust = self.root / "record.json", self.root / "trust.json"
        self.signer, self.signer_pub, self.signer_id = self.keys("signer")
        self.keeper, self.keeper_pub, self.keeper_id = self.keys("custodian")
        self.policy = dict(format="pach-retention-trust/v1", archive_keys=[self.signer_id],
                           custody_keys=[self.keeper_id], revoked=[], valid_until=2000)
        self.trust.write_text(json.dumps(self.policy))
        self.clock = self.enterContext(patch("pach_harness.custody.time"))
        self.clock.time.return_value = 1000
        store = Store(":memory:")
        try:
            self.tree = AgentTree.create(store, GOAL, "test").run(TreeFixture())
        finally:
            store.close()
        for event in self.tree["events"]:
            event["at"] = f'1970-01-01T00:15:{event["seq"]:02d}+00:00'
        self.run_id = self.tree["run_id"]
        self.details = dict(run_id=self.run_id, version="case-v1", retain_until=1200, hold=False,
                            objects={"manifest.json": "v7", "manifest.sig": "v8",
                                     "snapshot.json": "v9"})
        self.record.write_text(json.dumps(self.details))
        self.export = archive.export_archive(self.tree, self.bundle, signing_key=self.signer)

    def openssl(self, *args):
        return subprocess.run(["openssl", *args], capture_output=True, timeout=10, check=True,
                              env={"HOME": str(self.root), "OPENSSL_CONF": os.devnull}).stdout

    def keys(self, name):
        secret, public = self.root / (name + ".key"), self.root / (name + ".pem")
        self.openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", secret)
        self.openssl("pkey", "-in", secret, "-pubout", "-out", public)
        der = self.openssl("pkey", "-pubin", "-in", public, "-pubout", "-outform", "DER")
        return secret, public, sha256(der).hexdigest()

    def cli(self, command, *, status=0, receipt=None, key=None, signer=None, run_id=None):
        args = [command, self.bundle, receipt or self.receipt, "--archive-key", self.signer_pub,
                "--custody-key", key or self.keeper_pub, "--trust", self.trust]
        if command == "issue":
            args += ["--record", self.record, "--signing-key", signer or self.keeper]
        else:
            args += ["--receipt-sha256", self.pin, "--run-id", run_id or self.run_id]
        output = io.StringIO()
        with redirect_stdout(output):
            code = custody.main(list(map(str, args)))
        result = json.loads(output.getvalue())
        self.assertEqual(code, status, result)
        self.assertNotIn("snapshot", result)
        if command == "issue" and status != 2:
            self.pin = result["receipt_sha256"]
        if status == 2:
            self.assertEqual(result["receipt"], "unverified")
            self.assertEqual(result["retention"], "unknown")
        return result

    def test_reconstruct_without_runtime_or_signing_keys(self):
        self.cli("issue")
        self.signer.unlink()
        self.keeper.unlink()
        with patch("sqlite3.connect", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError):
            report = custody.verify_custody(
                self.bundle, self.receipt, trust=self.trust, archive_key=self.signer_pub,
                custody_key=self.keeper_pub, run_id=self.run_id, receipt_sha256=self.pin)
        self.assertEqual(report["snapshot"], self.export["snapshot"])
        self.assertEqual(report["integrity"], "verified")
        self.assertEqual(report["receipt"], "verified")
        self.assertEqual(report["completeness"], "complete")
        self.assertEqual(report["retention"], "active")
        self.assertEqual(report["storage_enforcement"], "unknown")
        self.assertEqual(report["target_effect"], "unknown")

    def test_archive_bytes_and_even_a_valid_replacement_signature(self):
        self.cli("issue")
        for file in self.bundle.iterdir():
            with self.subTest(name=file.name):
                original = file.read_bytes()
                file.write_bytes(original + b" ")
                self.cli("verify", status=2)
                file.write_bytes(original)
        replacement = self.root / "replacement"
        archive.export_archive(self.tree, replacement, signing_key=self.signer)
        # A new EC signature is valid for the identical manifest, but unretained.
        shutil.copyfile(replacement / "manifest.sig", self.bundle / "manifest.sig")
        archive.verify_archive(self.bundle, trusted_key=self.signer_pub)
        self.assertIn("does not match", self.cli("verify", status=2)["error"])

    def test_missing_changed_or_linked_receipt_and_extra_files(self):
        self.cli("issue")
        for file in list(self.receipt.iterdir()):
            with self.subTest(name=file.name):
                original = file.read_bytes()
                file.unlink()
                self.assertIn("Missing", self.cli("verify", status=2)["error"])
                file.symlink_to(self.record)
                self.cli("verify", status=2)
                file.unlink()
                file.write_bytes(original + b"!")
                self.cli("verify", status=2)
                file.write_bytes(original)
        for directory in (self.receipt, self.bundle):
            with self.subTest(directory=directory.name):
                extra = directory / "custody.pem"
                shutil.copyfile(self.keeper_pub, extra)
                self.cli("verify", status=2)
                self.assertIn("separately", self.cli("verify", status=2, key=extra)["error"])
                extra.unlink()

    def test_wrong_private_key_pin_or_run(self):
        self.cli("issue", signer=self.signer, status=2)
        self.assertFalse(self.receipt.exists())
        self.cli("issue")
        self.cli("issue", status=2)  # Fresh destination required.
        self.cli("verify", run_id="another-run", status=2)
        receipt = self.receipt / "receipt.json"
        receipt.write_bytes(receipt.read_bytes().replace(b'"v7"', b'"v1"'))
        self.assertIn("digest", self.cli("verify", status=2)["error"])
        sig = (self.receipt / "receipt.sig").read_bytes()
        self.pin = sha256(sha256(receipt.read_bytes()).digest() + sha256(sig).digest()).hexdigest()
        self.assertIn("verify", self.cli("verify", status=2)["error"])

    def test_rotation_then_revocation_for_both_roles(self):
        self.cli("issue")
        old_pin = self.pin
        new_key, new_pub, new_id = self.keys("successor")
        self.assertIn("Untrusted", self.cli("verify", key=new_pub, status=2)["error"])
        self.policy["custody_keys"].append(new_id)
        self.trust.write_text(json.dumps(self.policy))
        self.cli("verify", key=new_pub, status=2)
        self.cli("verify")
        new_receipt = self.root / "successor"
        self.cli("issue", receipt=new_receipt, key=new_pub, signer=new_key)
        new_pin = self.pin
        self.policy["revoked"].append(self.keeper_id)
        self.trust.write_text(json.dumps(self.policy))
        self.pin = old_pin
        self.assertIn("Revoked", self.cli("verify", status=2)["error"])
        self.pin = new_pin
        self.cli("verify", receipt=new_receipt, key=new_pub)
        self.policy["revoked"].append(self.signer_id)
        self.trust.write_text(json.dumps(self.policy))
        self.assertIn("Revoked", self.cli("verify", receipt=new_receipt, key=new_pub,
                                          status=2)["error"])

    def test_alias_of_signer_cannot_act_as_custodian(self):
        alias = self.root / "compressed.pem"
        self.openssl("ec", "-in", self.signer, "-pubout", "-conv_form", "compressed", "-out", alias)
        self.cli("issue", signer=self.signer, key=alias, status=2)
        self.policy["custody_keys"].append(self.signer_id)
        self.trust.write_text(json.dumps(self.policy))
        self.assertIn("Separate", self.cli("issue", signer=self.signer, key=alias, status=2)["error"])

    def test_receipt_rollback_hold_release_and_expiry(self):
        self.cli("issue")
        self.clock.time.return_value = 1100
        held = self.root / "held"
        self.record.write_text(json.dumps(dict(self.details, hold=True)))
        self.cli("issue", receipt=held)
        self.assertIn("digest", self.cli("verify", status=2)["error"])
        self.clock.time.return_value = 1200
        self.assertEqual(self.cli("verify", receipt=held)["retention"], "held")
        released = self.root / "released"
        self.record.write_text(json.dumps(self.details))
        self.cli("issue", receipt=released, status=1)
        self.cli("verify", receipt=held, status=2)
        report = self.cli("verify", receipt=released, status=1)
        self.assertEqual(report["retention"], "expired")
        self.assertEqual(report["integrity"], "verified")

    def test_clock_and_policy_boundaries(self):
        self.clock.time.return_value = 900
        self.assertIn("predates", self.cli("issue", status=2)["error"])
        self.clock.time.return_value = 1000
        self.cli("issue")
        self.clock.time.return_value = 999
        self.assertIn("time", self.cli("verify", status=2)["error"])
        self.clock.time.return_value = 1200
        self.assertEqual(self.cli("verify", status=1)["retention"], "expired")
        self.clock.time.return_value = 2000
        self.assertIn("policy", self.cli("verify", status=2)["error"])

    def test_strict_version_inventory_and_minimal_fields(self):
        for update in (dict(run_id="other"), dict(objects={}), dict(hold=1), dict(extra="data"),
                       dict(retain_until=True), dict(version="../v1"),
                       dict(objects=dict(self.details["objects"], extra="v1"))):
            with self.subTest(update=update):
                self.record.write_text(json.dumps(dict(self.details, **update)))
                self.cli("issue", status=2)
                self.assertFalse(self.receipt.exists())

    def test_signed_archives_can_still_have_missing_history(self):
        self.tree["events"][0]["summary"] = ""
        self.bundle = self.root / "incomplete"
        archive.export_archive(self.tree, self.bundle, signing_key=self.signer)
        self.cli("issue", status=1)
        result = self.cli("verify", status=1)
        self.assertEqual(result["receipt"], "verified")
        self.assertEqual(result["completeness"], "incomplete")
        self.assertTrue(result["gaps"])
