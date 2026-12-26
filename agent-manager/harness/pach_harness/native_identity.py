"""Verify a short-lived OIDC identity against an operator-owned native mapping.

Use one policy file per pinned issuer and audience. Supply the independently
authenticated Pachyderm WhoAmI principal and the scope required by the operation.
This check does not activate native auth, exchange sessions or grant permissions.
Install requirements-identity.txt in the trusted host environment only.

The policy has schema 1, a principals array of exact Principal records and a
revoked array of OIDC subjects. Publish changes atomically. An absent subject,
explicit revocation or unreadable policy denies the next request.
"""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_USER = re.compile(r"user:[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@[A-Za-z0-9.-]+")
_SUBJECT = re.compile(r"[!-~]{1,255}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_ROLES = ("manager", "worker", "observer")
_MAX_POLICY = 1024 * 1024


class IdentityDenied(PermissionError):
    """Fixed error safe for a caller to report without disclosing claims."""


class _Revoked(IdentityDenied):
    """Internal signal for a validated policy denying a known subject."""


@dataclass(frozen=True, repr=False)
class Principal:
    subject: str
    tenant: str
    project: str
    role: str
    principal: str


def _require(ok):
    if not ok:
        raise IdentityDenied("native_identity_denied")


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


def _object(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
    _require(isinstance(obj, dict))
    return obj


def _valid_principal(name):
    if name.startswith("robot:"):
        return bool(_LABEL.fullmatch(name.removeprefix("robot:")))
    return (len(name) <= 259 and _USER.fullmatch(name)
            and name.lower() != "user:kilgore@kilgore.trout"
            and all(_LABEL.fullmatch(part.lower()) for part in name.split("@")[1].split(".")))


def _mapping(path, subject):
    # Follow the operator's projected volume link anew on every request.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= _MAX_POLICY)
        raw = stream.read(_MAX_POLICY + 1)
        _require(len(raw) == info.st_size)
    policy = _object(raw)
    _require(policy.keys() == {"schema", "principals", "revoked"}
             and type(policy["schema"]) is int and policy["schema"] == 1
             and isinstance(policy["principals"], list) and isinstance(policy["revoked"], list))
    revoked = policy["revoked"]
    _require(all(isinstance(s, str) and _SUBJECT.fullmatch(s) for s in revoked)
             and len(revoked) == len(set(revoked)))
    subjects, names = {}, set()
    for row in policy["principals"]:
        _require(isinstance(row, dict)
                 and row.keys() == {"subject", "tenant", "project", "role", "principal"}
                 and all(isinstance(v, str) for v in row.values()))
        entry = Principal(**row)
        _require(_SUBJECT.fullmatch(entry.subject) and entry.subject not in subjects
                 and _valid_principal(entry.principal) and entry.principal.lower() not in names
                 and _LABEL.fullmatch(entry.tenant) and _LABEL.fullmatch(entry.project)
                 and entry.role in _ROLES)
        subjects[entry.subject] = entry
        names.add(entry.principal.lower())
    _require(subject in subjects)
    if subject in revoked:
        raise _Revoked("native_identity_denied")
    return subjects[subject]


class NativeIdentity:
    """One trusted HTTPS issuer, one client audience and one pinned RSA public key."""

    def __init__(self, *, issuer: str, audience: str, public_key: bytes,
                 policy_path: Path | str, max_lifetime_seconds: int = 300):
        try:
            import jwt
            from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            _require(isinstance(issuer, str) and re.fullmatch(r"https://[!-~]{1,2048}", issuer)
                     and not any(c in issuer for c in ("?", "#", "\\")))
            url = urlsplit(issuer)
            _require(url.hostname and url.username is None and url.port != 0 and not url.netloc.endswith(":")
                     and all(_LABEL.fullmatch(label) for label in url.hostname.split(".")))
            _require(isinstance(audience, str) and _SUBJECT.fullmatch(audience)
                     and type(max_lifetime_seconds) is int and max_lifetime_seconds > 0)
            self._policy = Path(policy_path)
            _require(self._policy.is_absolute())
            _require(isinstance(public_key, bytes) and len(public_key) <= 16384
                     and public_key.count(b"-----BEGIN ") == 1)
            self._key = load_pem_public_key(public_key)
            _require(isinstance(self._key, RSAPublicKey) and self._key.key_size >= 2048)
            self._jwt = jwt
            self._issuer = issuer
            self._audience = audience
            self._lifetime = max_lifetime_seconds
        except Exception:
            # Keep missing libraries and malformed trust material out of diagnostics.
            raise IdentityDenied("native_identity_unavailable") from None

    def _verify(self, token):
        _require(isinstance(token, str) and len(token) <= 16384 and _TOKEN.fullmatch(token))
        verified = self._jwt.decode_complete(
            token, self._key, algorithms=["RS256"], issuer=self._issuer, audience=self._audience,
            options={"require": ["iss", "sub", "aud", "iat", "exp"], "strict_aud": True,
                     "enforce_minimum_key_length": True},
        )
        # PyJWT verifies signatures and times. Reject ambiguous duplicate JSON keys
        # and coercible non-integer dates as well, including in signed tokens.
        for part in token.split(".")[:2]:
            _object(self._jwt.utils.base64url_decode(part))
        header, claims = verified["header"], verified["payload"]
        _require(header.keys() <= {"alg", "kid", "typ"} and header.get("typ", "JWT") == "JWT")
        _require(_SUBJECT.fullmatch(claims["sub"]) and claims.get("azp", self._audience) == self._audience)
        _require(all(type(claims[k]) is int and claims[k] >= 0 for k in ("iat", "exp", "nbf")
                     if k in claims) and 0 < claims["exp"] - claims["iat"] <= self._lifetime)
        return claims

    def authorize(self, token: str, *, tenant: str, project: str, role: str, principal: str) -> Principal:
        """Call for every request with trusted operation scope and native session identity."""
        try:
            claims = self._verify(token)
            entry = _mapping(self._policy, claims["sub"])
            _require(entry == Principal(claims["sub"], tenant, project, role, principal))
            if entry.principal.startswith("user:"):
                _require(claims.get("email_verified") is True
                         and claims.get("email") == entry.principal.removeprefix("user:"))
            return entry
        except Exception:
            # Token, policy and native identity failures are indistinguishable to callers.
            raise IdentityDenied("native_identity_denied") from None
