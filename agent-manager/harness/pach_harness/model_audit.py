"""Compare a pinned, signed Astra invocation manifest with a completed host case offline."""
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from . import archive, custody, host_readback, pach_auth
from .archive import _require

_MODEL = "gpt-6.3-astra"
_FILES = {"invocations.json": 16384, "invocations.sig": 1024}
_INVOCATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _signed_rows(directory, trusted_key, pin):
    files = custody._read_set(directory, _FILES)
    body, signature = files["invocations.json"], files["invocations.sig"]
    _require(custody._receipt_pin(body, signature) == pin, "Wrong invocation evidence pin")
    public = archive._read(trusted_key, 16384)
    _require(re.fullmatch(rb"-----BEGIN PUBLIC KEY-----\r?\n[A-Za-z0-9+/=\r\n]+"
                          rb"-----END PUBLIC KEY-----(?:\r?\n)?", public), "Expected one public PEM")
    # Verify exactly the key read above. Never look up a key named in the manifest.
    with TemporaryDirectory() as temp:
        key = Path(temp) / "public.pem"
        archive._write(key, public)
        archive._openssl(directory, key, body, signature=signature)
    record = archive._json(body)
    rows = record.get("invocations") if isinstance(record, dict) else None
    _require(isinstance(rows, list) and 0 < len(rows) <= 32, "Invalid invocation count")
    ids = [r.get("invocation_id") if isinstance(r, dict) else None for r in rows]
    _require(all(isinstance(value, str) and _INVOCATION.fullmatch(value) for value in ids)
             and len(set(ids)) == len(rows), "Expected distinct invocation IDs")
    return body, ids


def verify(runtime: Path, project: str, run_id: str, directory: Path, *,
           trusted_key: Path, audit_sha256: str) -> dict:
    """Check accepted proposals only. This does not establish the signer's independence."""
    _require(not directory.is_symlink() and not trusted_key.is_symlink(), "Unexpected link")
    runtime = runtime.resolve(strict=True)
    evidence = directory.resolve(strict=True)
    key = trusted_key.resolve(strict=True)
    _require(not runtime.is_relative_to(evidence) and not evidence.is_relative_to(runtime)
             and not key.is_relative_to(runtime) and not key.is_relative_to(evidence),
             "Supply the invocation evidence, host runtime and verification key separately")
    body, ids = _signed_rows(evidence, key, audit_sha256)
    with host_readback.validated_case(runtime, project) as (_, case, _, _, proposals):
        _require(case["run_id"] == run_id, "Unexpected host run")
        # Reconstruct every allowed field. Byte comparison rejects additional keys,
        # noncanonical encodings and JSON coercions such as true in place of 1.
        rows = [dict(step, invocation_id=value) for step, value in zip(proposals, ids, strict=True)]
        expected = dict(schema=1, model=_MODEL, project=project, run_id=run_id, invocations=rows)
        _require(body == archive._encode(expected), "Signed invocation history differs from the case")
    return dict(status="matched", model=_MODEL, accepted_steps=len(rows),
                issuer_independence="unverified", target_effect="unknown")


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    for name in ("--runtime", "--audit-dir", "--trusted-key"):
        parser.add_argument(name, type=Path, required=True)
    for name in ("--project", "--run-id", "--audit-sha256"):
        parser.add_argument(name, required=True)
    args = parser.parse_args(argv)
    try:
        result = verify(args.runtime, args.project, args.run_id, args.audit_dir,
                        trusted_key=args.trusted_key, audit_sha256=args.audit_sha256)
    except (RuntimeError, OSError, ValueError, LookupError, TypeError, AttributeError,
            StopIteration, sqlite3.Error, subprocess.SubprocessError):
        print('{"status":"hold","reason":"invocation_evidence_unverified"}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
