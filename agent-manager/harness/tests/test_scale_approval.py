"""Offline B23 tests with disposable signing keys and a controlled clock."""
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness.grants import Principal, Scale
from pach_harness.scale_approval import ScaleApproval, ScaleVerifier, canonical_bytes, parse_approval


class ScaleApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = Path(cls.enterClassContext(TemporaryDirectory()))
        for name in ("approver", "other"):
            cls.openssl("genpkey", "-algorithm", "EC", "-pkeyopt",
                        "ec_paramgen_curve:P-256", "-out", name)
            cls.openssl("pkey", "-in", name, "-pubout", "-out", name + ".pub")

    @classmethod
    def openssl(cls, *args, data=b""):
        return subprocess.run(
            [shutil.which("openssl"), *args], input=data, cwd=cls.keys, capture_output=True,
            env={"HOME": str(cls.keys), "OPENSSL_CONF": os.devnull},
            check=True, timeout=10).stdout

    def setUp(self):
        self.approval = ScaleApproval(
            tenant="shop", issuer="fixture", project="review-test",
            run_id=uuid4().hex, call_id=uuid4().hex, epoch_id=uuid4().hex,
            approval_id=uuid4().hex, requester="request", approver="review",
            writer="gateway", issued=1000, expires=1300, request=Scale())
        self.roles = {Principal("shop", "fixture", getattr(self.approval, role)): role
                      for role in ("requester", "approver", "writer")}
        self.clock = Mock(return_value=1000)
        self.public = Path(self.enterContext(TemporaryDirectory())) / "key.pub"
        self.public.write_bytes((self.keys / "approver.pub").read_bytes())
        self.verifier = ScaleVerifier(self.public, "review", self.roles, clock=self.clock)
        self.raw = canonical_bytes(self.approval)
        self.signature = self.sign(self.raw)

    def sign(self, data, name="approver"):
        return self.openssl("dgst", "-sha256", "-sign", name, data=data)

    def verify(self):
        return self.verifier.verify(self.approval, self.signature, Scale())

    def test_exact_typed_round_trip_and_digest(self):
        expected = {"format": "pach-harness-scale-approval/v1", **asdict(self.approval)}
        self.assertEqual(self.raw, json.dumps(expected, separators=(",", ":"), sort_keys=True).encode())
        parsed = parse_approval(self.raw)
        self.assertEqual(parsed, self.approval)
        self.assertIs(type(parsed.request), Scale)
        self.assertEqual(self.verifier.verify(parsed, self.signature, Scale()), sha256(self.raw).hexdigest())
        self.clock.return_value = 1299.99
        self.assertEqual(self.verify(), sha256(self.raw).hexdigest())

    def test_duplicate_incomplete_or_noncanonical_bytes_are_rejected(self):
        raw = self.raw
        missing = json.loads(raw)
        del missing["request"]["uid"]
        invalid = [
            raw + b"\n", b" " + raw, raw[:-1], bytearray(raw), raw.decode(), b"\xff", b"0" * 4097,
            b"null", b"[]", b'{"request":{}}', b"[" * 1200 + b"]" * 1200,
            json.dumps(missing, sort_keys=True, separators=(",", ":")).encode(),
            raw.replace(b'"fixture"', b'"fixture","issuer":"fixture"'),
            raw.replace(b'"uid":"U1"', b'"uid":"U1","uid":"U1"'),
            raw.replace(b'"issuer"', b'"extra":false,"issuer"'),
            raw.replace(b'"replicas":5', b'"replicas":5.0'),
            raw.replace(b'"issued":1000', b'"issued":NaN'),
            raw.replace(b'"uid":"U1"', b'"uid":"\\u00551"'),
            raw.replace(b'approval/v1', b'approval/v2'),
        ]
        for i, value in enumerate(invalid):
            with self.subTest(i=i), self.assertRaises(ValueError):
                parse_approval(value)
        for value in (None, raw, asdict(self.approval)):
            with self.assertRaises(ValueError):
                self.verifier.verify(value, self.signature, Scale())

    def test_signature_binds_all_valid_alternate_coordinates(self):
        changes = dict(project="peer", run_id=uuid4().hex, call_id=uuid4().hex, epoch_id=uuid4().hex,
                       approval_id=uuid4().hex, issued=999, expires=1200, requester="second",
                       approver="alternate", writer="worker")
        for role in ("requester", "approver", "writer"):
            self.roles[Principal("shop", "fixture", changes[role])] = role
        for field, value in changes.items():
            # Keep the alternate time window valid so only the signature differs.
            original = replace(self.approval, expires=1250)
            altered = replace(original, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verifier.verify(altered, self.sign(canonical_bytes(original)), Scale())
        other = replace(self.approval, approver="alternate")
        with self.assertRaises(ValueError):
            self.verifier.verify(other, self.sign(canonical_bytes(other)), Scale())

    def test_every_scale_field_is_fixed_in_approval_and_submission(self):
        changes = dict(ticket="CHG-1843", operation="delete", cluster="prod-01", namespace="other",
                       deployment="billing", uid="U2", resource_version="R2", previous=4, replicas=6)
        self.assertEqual(changes.keys(), asdict(Scale()).keys())
        for field, value in [*changes.items(), ("replicas", 5.0), ("previous", True)]:
            wrong = replace(Scale(), **{field: value})
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    canonical_bytes(replace(self.approval, request=wrong))
                with self.assertRaises(ValueError):
                    self.verifier.verify(self.approval, self.signature, wrong)
        with self.assertRaises(ValueError):
            self.verifier.verify(self.approval, self.signature, asdict(Scale()))

    def test_scope_actor_and_time_validation(self):
        for field, values in {
            "tenant": ("other", 1), "issuer": ("mock", None),
            "project": ("", "other/path", "UPPER", "x" * 64),
            "requester": ("", "review", "gateway", "an actor", "x" * 129, 1),
            "approver": ("request", "gateway", "review\n"), "writer": ("review", "request"),
            "issued": (-1, 999, 1000.0, True, 1300), "expires": (1000, 1301, 1300.0, None),
            "request": (None, asdict(Scale())),
            **{field: ("0" * 32, str(uuid4()), "X" * 32, 1)
               for field in ("run_id", "call_id", "epoch_id", "approval_id")},
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    canonical_bytes(replace(self.approval, **{field: value}))
        for now in (999, 1300, 1301, True, float("nan"), float("inf"), "1000"):
            self.clock.return_value = now
            with self.assertRaises(ValueError):
                self.verify()
        self.clock.side_effect = [1299, 1300]
        with self.assertRaises(ValueError):
            self.verify()

    def test_every_active_role_is_required_again_at_verification(self):
        self.verify()
        for principal, role in list(self.roles.items()):
            with self.subTest(role=role):
                self.roles.pop(principal)
                self.roles[replace(principal, tenant="other")] = role
                self.roles[replace(principal, issuer="other")] = role
                with self.assertRaises(ValueError):
                    self.verify()
                self.roles[principal] = "auditor"
                with self.assertRaises(ValueError):
                    self.verify()
                self.roles[principal] = role
        self.verify()

    def test_only_the_pinned_public_key_verifies(self):
        self.public.write_bytes((self.keys / "other.pub").read_bytes())
        self.verify()
        with self.assertRaises(ValueError):
            self.verifier.verify(self.approval, self.sign(self.raw, "other"), Scale())
        with self.assertRaises(ValueError):
            ScaleVerifier(self.public, "review", self.roles, clock=self.clock).verify(
                self.approval, self.signature, Scale())
        self.public.unlink()
        self.verify()
        self.public.symlink_to(self.keys / "approver.pub")
        for path in (self.public, self.keys / "missing", self.keys / "approver"):
            with self.assertRaises(ValueError):
                ScaleVerifier(path, "review", self.roles)
        self.public.unlink()
        self.public.write_bytes((self.keys / "approver.pub").read_bytes() * 2)
        with self.assertRaises(ValueError):
            ScaleVerifier(self.public, "review", self.roles)
        self.openssl("genpkey", "-algorithm", "EC", "-pkeyopt",
                     "ec_paramgen_curve:P-384", "-out", "wrong-curve")
        self.public.write_bytes(self.openssl("pkey", "-in", "wrong-curve", "-pubout"))
        with self.assertRaises(ValueError):
            ScaleVerifier(self.public, "review", self.roles)

    def test_invalid_detached_signature(self):
        for value in (None, b"", b"x" * 1025, bytearray(self.signature), self.signature[:-1],
                      self.signature + b"x", self.sign(self.raw + b"\n")):
            with self.assertRaises(ValueError):
                self.verifier.verify(self.approval, value, Scale())
        # Guard the size limit independently of this particular signature's length.
        with patch("pach_harness.scale_approval.archive._openssl") as verify:
            with self.assertRaises(ValueError):
                self.verifier.verify(self.approval, self.signature.ljust(73, b"x"), Scale())
            verify.assert_not_called()
