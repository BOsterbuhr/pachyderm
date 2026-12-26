"""Detached host approvals for one offline CHG-1842 fixture.

The host owns the approver key, active role map and clock. The caller must
match the signed run and epoch to current state and consume an approval once.
Verification alone does not authorize a delivery or establish target effects.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import time

from . import archive
from .grants import Principal, Scale, _exact
from .manager import canonical


_FORMAT = "pach-harness-scale-approval/v1"
_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_UUID4 = re.compile(r"[a-f0-9]{12}4[a-f0-9]{3}[89ab][a-f0-9]{15}")
_SUBJECT = re.compile(r"[!-~]{1,128}")
# OpenSSL dgst can read only the key's maximum signature length. Refuse
# longer inputs before verification so trailing bytes cannot be discarded.
_P256_MAX_SIGNATURE = 72


@dataclass(frozen=True, slots=True)
class ScaleApproval:
    tenant: str
    issuer: str
    project: str
    run_id: str
    call_id: str
    epoch_id: str
    approval_id: str
    requester: str
    approver: str
    writer: str
    issued: int
    expires: int
    request: Scale


def _require(ok):
    if not ok:
        raise ValueError("Invalid scale approval")


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def canonical_bytes(approval: ScaleApproval) -> bytes:
    """Validate the exact typed proposal and encode the domain-separated signing input."""
    _require(type(approval) is ScaleApproval and _exact(approval.request))
    _require(type(approval.tenant) is str and approval.tenant == "shop"
             and type(approval.issuer) is str and approval.issuer == "fixture"
             and _matches(_PROJECT, approval.project))
    ids = (approval.run_id, approval.call_id, approval.epoch_id, approval.approval_id)
    _require(all(_matches(_UUID4, value) for value in ids))
    actors = (approval.requester, approval.approver, approval.writer)
    _require(all(_matches(_SUBJECT, actor) for actor in actors) and len(set(actors)) == 3)
    _require(type(approval.issued) is int and type(approval.expires) is int
             and 0 <= approval.issued < approval.expires <= 253402300799
             and approval.expires - approval.issued <= 300)
    return canonical({"format": _FORMAT, **asdict(approval)}).encode("ascii")


def parse_approval(raw: bytes) -> ScaleApproval:
    """Reject duplicate fields, omitted defaults and alternate wire encodings."""
    _require(type(raw) is bytes and 0 < len(raw) <= 4096)
    try:
        obj = archive._json(raw)
        _require(type(obj) is dict and obj.pop("format", None) == _FORMAT
                 and type(obj.get("request")) is dict)
        obj["request"] = Scale(**obj["request"])
        approval = ScaleApproval(**obj)
        _require(canonical_bytes(approval) == raw)
        return approval
    except (TypeError, ValueError):
        raise ValueError("Invalid scale approval") from None


def _pin(public_key: Path) -> bytes:
    # Accept only one canonical public PEM, independent of the signed input.
    # Subsequent key-file replacement cannot change an existing verifier.
    try:
        data = archive._read(Path(public_key), 16384)
        openssl = shutil.which("openssl")
        _require(openssl and data.startswith(b"-----BEGIN PUBLIC KEY-----\n"))
        with TemporaryDirectory() as temp:
            result = subprocess.run(
                [openssl, "pkey", "-pubin", "-pubout", "-text_pub"], input=data, cwd=temp,
                env={"HOME": temp, "OPENSSL_CONF": os.devnull},
                capture_output=True, check=True, timeout=10).stdout
        pem, end, details = result.partition(b"-----END PUBLIC KEY-----\n")
        _require(end and data == pem + end and b"ASN1 OID: prime256v1" in details.splitlines())
        return data
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        raise ValueError("Invalid approver public key") from None


class ScaleVerifier:
    def __init__(self, public_key: Path, approver: str, roles: dict[Principal, str], *, clock=time):
        _require(_matches(_SUBJECT, approver) and type(roles) is dict and callable(clock))
        self._public = _pin(public_key)
        self._approver, self._roles, self._clock = approver, roles, clock

    def _current(self, approval):
        now = self._clock()
        _require(type(now) in (int, float) and approval.issued <= now < approval.expires)
        _require(approval.approver == self._approver)
        for role in ("requester", "approver", "writer"):
            principal = Principal(approval.tenant, approval.issuer, getattr(approval, role))
            active = self._roles.get(principal)
            _require(type(active) is str and active == role)

    def verify(self, approval: ScaleApproval, signature: bytes, submitted: Scale) -> str:
        """Check detached signature, freshness and current separation of authority."""
        data = canonical_bytes(approval)
        _require(_exact(submitted) and submitted == approval.request)
        _require(type(signature) is bytes and 0 < len(signature) <= _P256_MAX_SIGNATURE)
        self._current(approval)
        try:
            with TemporaryDirectory() as temp:
                key = Path(temp) / "approver.pub"
                archive._write(key, self._public)
                archive._openssl(Path(temp) / "proposal", key, data, signature=signature)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError("Invalid scale approval") from None
        self._current(approval)
        return sha256(data).hexdigest()
