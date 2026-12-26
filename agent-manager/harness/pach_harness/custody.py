"""Issue or verify a separate retention receipt for an offline signed tree."""

import argparse
from base64 import b64decode
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from . import archive
from .archive import _require

_FILES = {"manifest.json": 4096, "manifest.sig": 1024, "snapshot.json": archive._MAX_JSON}
_RECEIPT = {"receipt.json": 8192, "receipt.sig": 1024}
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+=-]{0,255}")


def _read_set(directory, expected):
    _require(not directory.is_symlink(), "Unexpected directory link")
    names = set(expected)
    with os.scandir(directory) as entries:
        for entry in entries:
            _require(entry.name in names, "Unexpected file in archive or receipt")
            names.remove(entry.name)
    _require(not names, "Missing archive or receipt file")
    return {name: archive._read(directory / name, limit) for name, limit in expected.items()}


def _public_key(source, public):
    # Normalize EC point representation before comparing the two roles.
    executable = shutil.which("openssl")
    _require(executable, "OpenSSL is required")
    data = archive._read(source, 16384)
    _require(data.startswith(b"-----BEGIN PUBLIC KEY-----"), "Expected a public PEM key")
    result = subprocess.run(
        [executable, "ec", "-pubin", "-pubout", "-conv_form", "uncompressed",
         "-param_enc", "named_curve"],
        input=data, cwd=public.parent, env={"HOME": str(public.parent), "OPENSSL_CONF": os.devnull},
        capture_output=True, timeout=10)
    _require(result.returncode == 0 and result.stdout, "Invalid EC public key")
    archive._write(public, result.stdout)
    der = b64decode(b"".join(result.stdout.splitlines()[1:-1]), validate=True)
    return sha256(der).hexdigest()


def _timestamp(value):
    return type(value) is int and 0 < value < 2**63


def _check_trust(policy, signer, custodian, now):
    fields = {"format", "archive_keys", "custody_keys", "revoked", "valid_until"}
    _require(isinstance(policy, dict) and set(policy) == fields
             and policy["format"] == "pach-retention-trust/v1", "Invalid trust policy")
    _require(_timestamp(policy["valid_until"]) and now < policy["valid_until"],
             "Expired or invalid trust policy")
    for role in ("archive_keys", "custody_keys", "revoked"):
        keys = policy[role]
        _require(isinstance(keys, list) and all(isinstance(k, str) and archive._DIGEST.fullmatch(k)
                                                for k in keys), "Invalid key list")
    _require(not set(policy["archive_keys"]).intersection(policy["custody_keys"]),
             "Separate signing and custody keys are required")
    _require(signer in policy["archive_keys"] and custodian in policy["custody_keys"],
             "Untrusted archive or custody key")
    _require(not {signer, custodian}.intersection(policy["revoked"]), "Revoked key")


def _body(record, issued_at, files, signer, custodian, report):
    # Archive verification has already checked the order and UTC offsets.
    _require(all(datetime.fromisoformat(event["at"]).timestamp() < issued_at + 1
                 for event in report["snapshot"]["events"] if event.get("at")),
             "Receipt predates a recorded event")
    fields = {"run_id", "version", "objects", "retain_until", "hold"}
    _require(isinstance(record, dict) and set(record) == fields
             and record["run_id"] == report["run_id"],
             "Invalid retention record or wrong run")
    objects = record["objects"]
    _require(isinstance(objects, dict) and objects.keys() == files.keys()
             and all(isinstance(v, str) and _VERSION.fullmatch(v)
                     for v in [record["version"], *objects.values()]), "Invalid object versions")
    _require(_timestamp(record["retain_until"]) and type(record["hold"]) is bool,
             "Invalid deadline or hold")
    inventory = {name: dict(bytes=len(data), sha256=sha256(data).hexdigest())
                 for name, data in files.items()}
    return archive._encode(dict(format="pach-retention/v1", issued_at=issued_at, record=record,
                                inventory=inventory, archive_key=signer, custody_key=custodian))


@contextmanager
def _review(directory, receipt, archive_key, custody_key, trust, *extra):
    roots = (directory.resolve(), receipt.resolve())
    _require(not roots[0].is_relative_to(roots[1]) and not roots[1].is_relative_to(roots[0]),
             "Keep the receipt separate from the archive")
    inputs = (trust, archive_key, custody_key, *extra)
    _require(all(not path.resolve().is_relative_to(root) for path in inputs for root in roots),
             "Supply the keys and policy separately")

    # Reconstruct and hash the same bounded bytes, even if the originals change.
    files = _read_set(directory, _FILES)
    with tempfile.TemporaryDirectory() as work:
        base = Path(work).resolve()
        signer, custodian = base / "archive.pem", base / "custody.pem"
        archive_id = _public_key(archive_key, signer)
        custody_id = _public_key(custody_key, custodian)
        now = int(time.time())
        _check_trust(archive._json(archive._read(trust, 16384)), archive_id, custody_id, now)
        copy = base / "archive"
        copy.mkdir(mode=0o700)
        for name, data in files.items():
            archive._write(copy / name, data)
        report = archive.verify_archive(copy, trusted_key=signer)
        yield report, files, custodian, archive_id, custody_id, now


def _receipt_pin(body, signature):
    # Pin both exact files. Some OpenSSL versions ignore trailing signature bytes.
    return sha256(sha256(body).digest() + sha256(signature).digest()).hexdigest()


def _result(report, status, pin, record, issued_at, now):
    retention = "active" if now < record["retain_until"] else "expired"
    return dict(report, receipt=status, retention="held" if record["hold"] else retention,
                storage_enforcement="unknown", version=record["version"], issued_at=issued_at,
                retain_until=record["retain_until"], receipt_sha256=pin)


def issue_receipt(directory: Path, receipt: Path, *, archive_key: Path, custody_key: Path,
                  trust: Path, record: Path, signing_key: Path) -> dict:
    """Sign a custodian's version inventory. Never update an existing receipt."""
    with _review(directory, receipt, archive_key, custody_key, trust, record, signing_key) as review:
        report, files, custodian, archive_id, custody_id, now = review
        details = archive._json(archive._read(record, 4096))
        body = _body(details, now, files, archive_id, custody_id, report)
        signature = archive._openssl(receipt, signing_key, body)
        _require(0 < len(signature) <= _RECEIPT["receipt.sig"], "Invalid signature size")
        archive._openssl(receipt, custodian, body, signature=signature)
        receipt.mkdir(mode=0o700)
        archive._write(receipt / "receipt.json", body)
        archive._write(receipt / "receipt.sig", signature)
        return _result(report, "issued", _receipt_pin(body, signature), details, now, now)


def verify_custody(directory: Path, receipt: Path, *, archive_key: Path, custody_key: Path,
                   trust: Path, run_id: str, receipt_sha256: str) -> dict:
    """Reconstruct the case selected by an independently obtained receipt pin."""
    with _review(directory, receipt, archive_key, custody_key, trust) as review:
        report, files, custodian, archive_id, custody_id, now = review
        _require(report["run_id"] == run_id, "Unexpected run")
        received = _read_set(receipt, _RECEIPT)
        body, signature = received["receipt.json"], received["receipt.sig"]
        _require(_receipt_pin(body, signature) == receipt_sha256, "Unexpected receipt digest")
        archive._openssl(receipt, custodian, body, signature=signature)
        parsed = archive._json(body)
        _require(isinstance(parsed, dict) and _timestamp(parsed.get("issued_at"))
                 and parsed["issued_at"] <= now, "Invalid receipt time")
        record, issued_at = parsed.get("record"), parsed["issued_at"]
        _require(body == _body(record, issued_at, files, archive_id, custody_id, report),
                 "Receipt does not match the signed archive or keys")
        return _result(report, "verified", receipt_sha256, record, issued_at, now)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("issue", allow_abbrev=False)
    verify = commands.add_parser("verify", allow_abbrev=False)
    for command in (issue, verify):
        command.add_argument("directory", type=Path)
        command.add_argument("receipt", type=Path)
        for name in ("--archive-key", "--custody-key", "--trust"):
            command.add_argument(name, type=Path, required=True)
    issue.add_argument("--record", type=Path, required=True)
    issue.add_argument("--signing-key", type=Path, required=True)
    verify.add_argument("--run-id", required=True)
    verify.add_argument("--receipt-sha256", required=True)
    args = vars(parser.parse_args(argv))
    action = issue_receipt if args.pop("command") == "issue" else verify_custody
    try:
        report = action(**args)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, archive.ArchiveError) else "Check files, keys and OpenSSL"
        print(json.dumps(dict(receipt="unverified", integrity="unverified", completeness="unknown",
                              retention="unknown", error=reason)))
        return 2
    del report["snapshot"]
    print(json.dumps(report, sort_keys=True))
    return 1 if report["gaps"] or report["retention"] == "expired" else 0


if __name__ == "__main__":
    raise SystemExit(main())
