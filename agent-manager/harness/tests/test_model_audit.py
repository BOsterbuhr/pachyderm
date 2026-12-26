"""An isolated test issuer records the synthetic host's input proposals."""
from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest

from pach_harness import archive, model_audit

if __package__:
    from . import test_host_readback as fixture
else:
    import test_host_readback as fixture


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class ModelAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.private, cls.public = root / "issuer", root / "issuer.pem"
        for name in ("issuer", "other"):
            subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                            "ec_paramgen_curve:P-256", "-out", root / name], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", root / name, "-pubout", "-out",
                            root / (name + ".pem")], check=True, capture_output=True)

    def setUp(self):
        readback = fixture.ReadbackTests()
        self.addCleanup(readback.doCleanups)
        readback.setUp()
        readback.finish(free=600)
        self.host = readback.host
        self.audit = Path(self.enterContext(TemporaryDirectory()))
        self.body = self.audit / "invocations.json"
        self.signature = self.audit / "invocations.sig"
        self.run_id = json.loads((self.host.case / "host.json").read_bytes())["run_id"]
        # Match the proposals that entered the guest, independently of the journal reader.
        self.rows = [dict(actor="a2" if n == 2 else "a1", invocation_id=f"response-{n}",
                          step_id=packet["step_id"],
                          proposal_sha256=sha256(encode(packet["proposal"])).hexdigest())
                     for n, packet in enumerate(self.host.guest.packets, 1)]
        self.record = dict(schema=1, project=self.host.project, run_id=self.run_id,
                           model="gpt-6.3-astra", invocations=self.rows)
        self.issue()

    def pin(self):
        return sha256(sha256(self.body.read_bytes()).digest() +
                      sha256(self.signature.read_bytes()).digest()).hexdigest()

    def issue(self, body=None):
        raw = encode(self.record) if body is None else body
        self.body.write_bytes(raw)
        self.signature.write_bytes(archive._openssl(self.audit, self.private, raw))
        self.digest = self.pin()

    def check(self, *, matched=False, **changes):
        options = dict(runtime=self.host.root, project=self.host.project, run_id=self.run_id,
                       audit_dir=self.audit, trusted_key=self.public, audit_sha256=self.digest)
        options.update(changes)
        args = [arg for key, value in options.items() for arg in ("--" + key.replace("_", "-"), str(value))]
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            status = model_audit.main(args)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(status, 0 if matched else 1)
        expected = (dict(status="matched", model="gpt-6.3-astra", accepted_steps=7,
                         issuer_independence="unverified", target_effect="unknown")
                    if matched else dict(status="hold", reason="invocation_evidence_unverified"))
        self.assertEqual(json.loads(out.getvalue()), expected)
        self.assertFalse(self.host.principals)
        self.assertFalse(self.host.cluster.commands)
        self.host.read.assert_not_called()
        self.host.stop.assert_not_called()
        self.assertEqual(len(self.host.guest.packets), 7)

    def test_full_offline_match_without_mutation_or_live_readback(self):
        files = {path: path.read_bytes() for path in self.host.case.iterdir()}
        self.check(matched=True)
        self.assertEqual(files, {path: path.read_bytes() for path in self.host.case.iterdir()})
        self.check(run_id="another-run")
        self.check(project="pam-tree-0000000000")

    def test_reject_other_case_model_and_noncanonical_signed_bytes(self):
        for change in [dict(schema=True), dict(model="other"), dict(project="pam-tree-0000000000"),
                       dict(run_id="another-run"), dict(authority="untrusted")]:
            with self.subTest(change=change):
                self.issue(encode(self.record | change))
                self.check()
        raw = encode(self.record)
        for bad in (raw + b"\n", b'{"schema":1,' + raw[1:], b"[]", b"{"):
            self.issue(bad)
            self.check()

    def test_signed_omission_addition_reordering_substitution_and_reused_id(self):
        a, b, *tail = self.rows
        for rows in ([], self.rows[1:], [a, b, *tail, dict(a, invocation_id="excess")],
                     [b, a, *tail], [a, None, *tail]):
            self.issue(encode(self.record | dict(invocations=rows)))
            self.check()
        for change in [dict(actor="a1"), dict(step_id=a["step_id"]), dict(proposal_sha256="a" * 64),
                       dict(invocation_id=a["invocation_id"]), dict(invocation_id=""),
                       dict(invocation_id=True), dict(invocation_id="x" * 129), dict(extra=1)]:
            with self.subTest(change=change):
                self.issue(encode(self.record | dict(invocations=[a, b | change, *tail])))
                self.check()

    def test_key_and_receipt_pin_must_both_match(self):
        self.check(trusted_key=self.public.with_name("other.pem"))
        self.check(trusted_key=self.private)
        self.check(audit_sha256="0" * 64)
        original = self.signature.read_bytes()
        self.signature.write_bytes(original + b"extra")
        self.check()
        self.signature.write_bytes(b"invalid")
        self.check(audit_sha256=self.pin())
        self.signature.write_bytes(original)
        self.body.write_bytes(self.body.read_bytes().replace(b"response-1", b"response-9"))
        self.check(audit_sha256=self.pin())

    def test_reject_embedded_key_and_aliased_or_unbounded_inputs(self):
        key = self.host.root / "issuer.pem"
        key.write_bytes(self.public.read_bytes())
        self.check(trusted_key=key)
        self.body.unlink()
        self.check()
        body = encode(self.record)
        other = self.host.root / "manifest"
        other.write_bytes(body)
        self.body.symlink_to(other)
        self.check()
        self.body.unlink()
        self.body.write_bytes(b"x" * 16385)
        self.check(audit_sha256=self.pin())
        self.body.write_bytes(body)
        extra = self.audit / "extra"
        extra.write_bytes(self.public.read_bytes())
        self.check(trusted_key=extra)
        self.check()

    def test_modified_sandbox_receipt_invalidates_original_manifest(self):
        with closing(sqlite3.connect(self.host.case / "calls.db")) as db, db:
            where = "WHERE call_id='2/sandbox' AND status='completed'"
            receipt = json.loads(db.execute("SELECT receipt FROM call_events " + where).fetchone()[0])
            receipt["result"]["reason"] = "Altered reason"
            db.execute("UPDATE call_events SET receipt=? " + where, (json.dumps(receipt),))
        self.check()
