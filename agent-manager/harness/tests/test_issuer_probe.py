"""No cluster dependency. The signing keys are per-test synthetic fixtures."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from pach_harness import issuer_probe as issuer, native_identity as identity

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
except ImportError:
    jwt = None


class IssuerBoundaries(unittest.TestCase):
    def test_discovery_paths_are_constants(self):
        base = issuer.provider.ISSUER
        doc = dict(issuer=base, authorization_endpoint=base + "/auth", token_endpoint=base + "/token",
                   jwks_uri=base + "/keys", id_token_signing_alg_values_supported=["RS256"],
                   token_endpoint_auth_methods_supported=["client_secret_basic"])
        issuer._discovery(doc)
        for field in doc:
            with self.subTest(field=field), self.assertRaises(issuer.pach_auth.Blocked):
                issuer._discovery(doc | {field: "https://untrusted.invalid"})
        with patch.object(issuer, "HTTPSConnection") as network:
            for path in ("/dex/keys", "/dex/userinfo", "/dex/auth", "https://untrusted.invalid"):
                with self.assertRaises(issuer.pach_auth.Blocked):
                    issuer._request(None, path, secret="fixture", code="example")
            network.assert_not_called()

    def test_unhandled_failure_does_not_expose_profile(self):
        capture = StringIO()
        with patch.object(issuer, "_run", side_effect=ValueError("private profile")), redirect_stdout(capture):
            self.assertEqual(issuer.main(["--runtime", ".", "check"]), 1)
        self.assertEqual(json.loads(capture.getvalue()), dict(status="blocked", reason="identity_unverified"))

    def test_wrong_callback_state_never_goes_to_exchange(self):
        login = issuer.login
        url = login._CALLBACK + "?code=opaque&state=first"
        self.assertEqual(login._callback_parameters(url, "first")["code"], "opaque")
        for invalid in (url.replace("first", "second"), url + "&state=first",
                        url.replace("127.0.0.1", "localhost"), url + "#fragment"):
            with self.assertRaises(login.Blocked):
                login._callback_parameters(invalid, "first")


@unittest.skipUnless(jwt, "Requires the pinned JWT dependencies")
class SignedIssuer(unittest.TestCase):
    def setUp(self):
        self.policy = Path(self.enterContext(tempfile.TemporaryDirectory())) / "policy"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        fields = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        self.public = {field: fields[field] for field in ("kty", "n", "e")}
        self.public.update(kid="first", alg="RS256", use="sig")
        self.now = int(time.time())
        self.nonce = "n" * 42
        self.email = "pilot@example.invalid"

    def sign(self, **change):
        claims = dict(iss=issuer.provider.ISSUER, sub="fixture", aud=issuer.CLIENT, email=self.email,
                      email_verified=True, iat=self.now, exp=self.now+300, nonce=self.nonce)
        return jwt.encode(claims | change, self.key, algorithm="RS256", headers=dict(kid="first"))

    def test_key_selection_requires_one_matching_signing_key(self):
        token = self.sign()
        for keys in ([], [self.public] * 2, [dict(self.public, kid="other")],
                     [dict(self.public, use="enc")], [dict(self.public, kty="EC")],
                     [dict(self.public, alg="HS256")], [dict(self.public, url="https://example.invalid")]):
            with self.assertRaises(issuer.pach_auth.Blocked):
                issuer._public_key(token, dict(keys=keys))

    def test_issuer_audience_time_nonce_and_verified_identity(self):
        public = issuer._public_key(self.sign(), dict(keys=[self.public]))
        gate, sub, exp = issuer._verify_login(self.sign(), public, self.nonce, self.email, self.policy)
        self.assertIsInstance(gate, identity.NativeIdentity)
        self.assertEqual((sub, exp), ("fixture", self.now + 300))
        for change in (dict(iss="https://example.invalid"), dict(aud="another"), dict(nonce=None),
                       dict(email_verified=False), dict(email="other@example.invalid"),
                       dict(azp="wrong"), dict(exp=self.now + 301), dict(exp=self.now - 1)):
            with self.subTest(claim=list(change)), self.assertRaises((identity.IdentityDenied,
                                                                     issuer.pach_auth.Blocked,
                                                                     jwt.InvalidTokenError)):
                issuer._verify_login(self.sign(**change), public, self.nonce, self.email, self.policy)
