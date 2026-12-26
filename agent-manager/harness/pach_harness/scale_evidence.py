"""Read-only CHG-1842 response verification for a historical signed approval.

The host supplies the three trust anchors and document pins independently.
The manager must still match the delivery, revision, project and attempt
timeline. A response proves neither workload readiness nor new authority.
"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from . import archive, target_audit
from .scale_approval import ScaleApproval, _P256_MAX_SIGNATURE, _pin, parse_approval


@dataclass(frozen=True, slots=True)
class ScaleEvidence:
    approval: ScaleApproval
    delivery_id: UUID
    event_id: UUID
    response: int
    revision: str
    digest: str
    ticket_pin: str
    audit_pin: str
    window_start: datetime
    response_time: datetime
    window_end: datetime


def _require(condition):
    if not condition:
        raise ValueError("Invalid scale evidence")


def _keys(directory, scratch, paths):
    """Pin once and compare public points, including across PEM encodings."""
    seen = set()
    openssl = shutil.which("openssl")
    _require(openssl)
    for name, path in paths.items():
        path = Path(path)
        _require(not path.resolve(strict=True).is_relative_to(directory))
        public = _pin(path)
        normalized = subprocess.run(
            [openssl, "ec", "-pubin", "-pubout", "-conv_form", "uncompressed"],
            input=public, cwd=scratch, env={"HOME": str(scratch), "OPENSSL_CONF": os.devnull},
            capture_output=True, check=True, timeout=10).stdout
        _require(normalized and normalized not in seen)
        seen.add(normalized)
        archive._write(scratch / name, public)


def _document(directory, name, key, pin):
    # Read each signed file once. Apply the stricter P-256 signature size
    # limit to the ticket and audit as well as the detached approval.
    raw = archive._read(directory / (name + ".json"), 1 << 20)
    signature = archive._read(directory / (name + ".sig"), _P256_MAX_SIGNATURE)
    _require(target_audit._hex(pin) and sha256(raw).hexdigest() == pin)
    archive._openssl(directory, key, raw, signature=signature)
    obj = archive._json(raw)
    _require(type(obj) is dict and type(obj.get("schema")) is int and obj["schema"] == 1)
    return obj


def verified_scale_evidence(directory, *, approval: bytes, approval_signature: bytes, approver_key,
                            ticket_key, audit_key, ticket_sha256: str, audit_sha256: str) -> ScaleEvidence:
    """Accept one exact signed response. No live role checks, resends or ledger writes."""
    try:
        directory = Path(directory)
        _require(not directory.is_symlink() and directory.is_dir())
        directory = directory.resolve(strict=True)
        signed = parse_approval(approval)
        digest = sha256(approval).hexdigest()
        _require(type(approval_signature) is bytes and 0 < len(approval_signature) <= _P256_MAX_SIGNATURE)
        with TemporaryDirectory() as temp:
            scratch = Path(temp)
            _keys(directory, scratch, dict(approver=approver_key, ticket=ticket_key, audit=audit_key))
            archive._openssl(directory, scratch / "approver", approval, signature=approval_signature)
            ticket = _document(directory, "ticket", scratch / "ticket", ticket_sha256)
            audit = _document(directory, "audit", scratch / "audit", audit_sha256)

        expected = target_audit._ticket(ticket)
        _require(expected is not None and ticket["run"] == signed.run_id
                 and expected["grant"] == digest
                 and expected["writer"] == sha256(signed.writer.encode("utf-8")).hexdigest())
        result = target_audit._scan(ticket, audit, ticket_sha256, expected)
        _require(result["coverage"] == "complete" and result["decision"] == "reconciled"
                 and result["response_code"] in (200, 409, 429))
        delivery, event = UUID(expected["attempt"]), UUID(expected["auditID"])
        _require(delivery.int and event.int)
        return ScaleEvidence(
            approval=signed, delivery_id=delivery, event_id=event, response=result["response_code"],
            revision=ticket["revision"], digest=digest, ticket_pin=ticket_sha256, audit_pin=audit_sha256,
            window_start=target_audit._time(ticket["window"]["start"]),
            response_time=target_audit._time(audit["events"][0]["stageTimestamp"]),
            window_end=target_audit._time(ticket["window"]["end"]))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("Invalid scale evidence") from None
