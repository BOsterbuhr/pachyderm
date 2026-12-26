"""Synthetic identity fixtures. Signing keys stay in memory for this test process."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from pach_harness import native_identity as identity

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
except ImportError:
    jwt = None


ISSUER = "https://issuer.example.invalid/dex"
AUDIENCE = "pam-host"
USER = dict(tenant="synthetic", project="pam-a", role="observer", principal="user:reader@example.invalid")
ROBOT = dict(tenant="peer", project="pam-b", role="worker", principal="robot:worker-1")
READER = dict(USER, subject="person-1")
WORKER = dict(ROBOT, subject="service-1")
POLICY = dict(schema=1, principals=[READER, WORKER], revoked=[])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = Path(self.enterContext(tempfile.TemporaryDirectory())) / "subjects.json"
        self.policy.write_text(json.dumps(POLICY))

    def test_missing_dependency_blocks_initialization(self):
        with patch.dict(sys.modules, {"jwt": None}), self.assertRaisesRegex(
                identity.IdentityDenied, "^native_identity_unavailable$"):
            identity.NativeIdentity(issuer=ISSUER, audience=AUDIENCE, public_key=b"untrusted",
                                    policy_path=self.policy)

    def test_subject_and_native_principal_must_be_unique(self):
        self.assertEqual(identity._mapping(self.policy, "person-1"), identity.Principal(**READER))
        for entry in (READER, dict(READER, role="manager"), dict(WORKER, subject="person-1"),
                      dict(READER, subject="other"),
                      dict(READER, subject="other", principal="user:READER@example.invalid")):
            self.policy.write_text(json.dumps(dict(POLICY, principals=[READER, entry])))
            with self.assertRaises(identity.IdentityDenied):
                identity._mapping(self.policy, "person-1")

    def test_invalid_sibling_blocks_policy(self):
        for change in (dict(role="admin"), dict(project="../pam-a"), dict(tenant="a-"),
                       dict(subject=""), dict(subject="x" * 256), dict(subject=None),
                       dict(principal="pach:root"), dict(principal="robot:Agent"),
                       dict(principal="robot:-name"), dict(principal="robot:bad/tenant"),
                       dict(principal="user:kilgore@kilgore.trout"), dict(principal="user:robot"),
                       dict(principal="user:test@bad..email"), dict(extra=True)):
            with self.subTest(change=change):
                self.policy.write_text(json.dumps(dict(POLICY, principals=[READER, WORKER | change])))
                with self.assertRaises(identity.IdentityDenied):
                    identity._mapping(self.policy, "person-1")

    def test_unknown_schema_malformed_revocation_and_duplicates_are_denied(self):
        for change in (dict(schema=True), dict(schema=2), dict(extra=False), dict(revoked=None),
                       dict(revoked=[123]), dict(revoked=["a", "a"]), dict(principals={})):
            with self.subTest(change=change):
                self.policy.write_text(json.dumps(POLICY | change))
                with self.assertRaises(identity.IdentityDenied):
                    identity._mapping(self.policy, "person-1")
        self.policy.write_text('{"revoked":["person-1"],' + json.dumps(POLICY)[1:])
        with self.assertRaises(identity.IdentityDenied):
            identity._mapping(self.policy, "person-1")


@unittest.skipUnless(jwt, "Install requirements-identity.txt for signed OIDC fixtures")
class SignedIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        self.policy = Path(self.enterContext(tempfile.TemporaryDirectory())) / "subjects.json"
        self.policy.write_text(json.dumps(POLICY))
        self.config = dict(issuer=ISSUER, audience=AUDIENCE, public_key=self.public_key,
                           policy_path=self.policy)
        self.verifier = identity.NativeIdentity(**self.config)
        self.now = int(time.time())
        self.claims = dict(iss=ISSUER, aud=AUDIENCE, sub="person-1", iat=self.now - 10,
                           exp=self.now + 90, email="reader@example.invalid", email_verified=True)

    def token(self, **changes):
        return jwt.encode(self.claims | changes, self.key, algorithm="RS256")

    def denied(self, token, **change):
        with self.assertRaisesRegex(identity.IdentityDenied, "^native_identity_denied$"):
            self.verifier.authorize(token, **(USER | change))

    def test_only_configured_public_rsa_key_and_absolute_policy_path(self):
        ec_key = ec.generate_private_key(ec.SECP256R1()).public_key()
        other = ec_key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        for invalid in (dict(public_key=other), dict(public_key=b"invalid"),
                        dict(public_key=self.public_key * 2), dict(policy_path="relative"),
                        dict(issuer="http://issuer.example.invalid"), dict(issuer=ISSUER + "?client=X"),
                        dict(issuer="https://issuer.example.invalid:/dex"),
                        dict(issuer="https://user@example.invalid"), dict(audience=""),
                        dict(max_lifetime_seconds=True), dict(max_lifetime_seconds=0)):
            with self.assertRaises(identity.IdentityDenied):
                identity.NativeIdentity(**(self.config | invalid))

    def test_human_requires_verified_matching_native_email(self):
        reader = self.verifier.authorize(self.token(azp=AUDIENCE), **USER)
        self.assertEqual(reader, identity.Principal(**READER))
        self.assertNotIn(USER["principal"], repr(reader))
        for token in (self.token(email_verified=False), self.token(email_verified=1),
                      self.token(email="other@example.invalid"), self.token(email=None),
                      self.token(sub="service-1"), self.token(sub="absent")):
            self.denied(token)

    def test_robot_is_mapped_by_subject_only_and_cannot_choose_scope(self):
        claims = dict(iss=ISSUER, aud=AUDIENCE, sub="service-1", iat=self.now - 10, exp=self.now + 90)
        token = jwt.encode(claims, self.key, algorithm="RS256")
        self.assertEqual(self.verifier.authorize(token, **ROBOT), identity.Principal(**WORKER))
        self.denied(token)
        self.denied(self.token(), **ROBOT)
        self.denied(self.token(sub="robot:worker-1"), **ROBOT)
        for field, value in (("role", "manager"), ("tenant", "peer"), ("project", "pam-b"),
                             ("principal", "robot:worker-1")):
            self.denied(self.token(**{field: value}), **{field: value})

    def test_revocation_removal_and_bad_file_fail_closed_between_requests(self):
        token = self.token()
        self.verifier.authorize(token, **USER)
        for policy in (dict(POLICY, revoked=["person-1"]), dict(POLICY, principals=[WORKER])):
            replacement = self.policy.with_suffix(".new")
            replacement.write_text(json.dumps(policy))
            replacement.replace(self.policy)
            self.denied(token)
            self.verifier.authorize(self.token(sub="service-1"), **ROBOT)
        self.policy.unlink()
        self.denied(token)
        for raw in (b"\xff", b"{" * 10000, b" " * (identity._MAX_POLICY + 1)):
            self.policy.write_bytes(raw)
            self.denied(token)

    def test_issuer_audience_time_and_claim_types(self):
        for field in ("iss", "aud", "sub", "exp", "iat", "email", "email_verified"):
            incomplete = dict(self.claims)
            del incomplete[field]
            self.denied(jwt.encode(incomplete, self.key, algorithm="RS256"))
        for change in (dict(iss=ISSUER + "/"), dict(aud="other"), dict(aud=[AUDIENCE]),
                       dict(aud=[AUDIENCE, "other"]), dict(azp="other"),
                       dict(exp=self.now), dict(exp=self.now + 291), dict(iat=self.now + 30),
                       dict(nbf=self.now + 30), dict(exp=float(self.now + 1)),
                       dict(iat=str(self.now)), dict(nbf=False), dict(sub=1)):
            with self.subTest(change=change):
                self.denied(self.token(**change))
        self.verifier.authorize(self.token(nbf=self.now - 1, exp=self.now + 290), **USER)
        self.verifier = identity.NativeIdentity(**self.config, max_lifetime_seconds=60)
        self.denied(self.token())

    def test_signature_headers_and_signed_duplicate_claims(self):
        self.denied(jwt.encode(self.claims, self.other_key, algorithm="RS256"))
        self.denied(jwt.encode(self.claims, self.key, algorithm="RS512"))
        for headers in (dict(typ="at+jwt"), dict(jku="https://example.invalid/keys")):
            self.denied(jwt.encode(self.claims, self.key, algorithm="RS256", headers=headers))
        payload = b'{"sub":"other",' + json.dumps(self.claims).encode()[1:]
        self.denied(jwt.api_jws.encode(payload, self.key, algorithm="RS256"))
        for bad in (None, b"not-a-token", "opaque", "x" * 16385, self.token() + "\n"):
            self.denied(bad)
