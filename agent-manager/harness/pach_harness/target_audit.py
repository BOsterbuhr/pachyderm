"""Offline reconciliation of a redacted CHG-1842 ticket and a closed target audit window."""
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from . import archive
from .grants import Scale
from .manager import canonical
from .pach_auth import _Parser
from .stage_gateway import ScalePatch


_TICKET = {"schema", "revision", "request", "run", "window", "expected"}
_EVENT = {"seq", "auditID", "stage", "stageTimestamp", "verb", "requestURI", "writer",
          "attempt", "body_sha256", "dryRun", "responseStatus"}
_TARGET = ScalePatch("", b"")
# Reconstruct the expected JSON Patch independently of any recorded client payload.
_PATCH = [
    dict(op="test", path="/metadata/uid", value=Scale().uid),
    dict(op="test", path="/metadata/resourceVersion", value=Scale().resource_version),
    dict(op="test", path="/spec/replicas", value=Scale().previous),
    dict(op="replace", path="/spec/replicas", value=Scale().replicas),
]
_BODY_DIGEST = sha256(canonical(_PATCH).encode()).hexdigest()


def _require(condition):
    if not condition:
        raise ValueError("Invalid target evidence")


def _hex(value, length=64):
    return type(value) is str and len(value) == length and re.fullmatch("[a-f0-9]+", value)


def _time(text):
    _require(type(text) is str and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", text))
    return datetime.fromisoformat(text)


def _signed(directory, name, key, pin):
    raw = archive._read(directory / (name + ".json"), 1 << 20)
    _require(_hex(pin) and sha256(raw).hexdigest() == pin)
    signature = archive._read(directory / (name + ".sig"), 1024)
    # Verify with the same normalized public key that we compare for separation.
    # A second path or a different PEM encoding does not establish independence.
    key = Path(key)
    _require(not key.resolve(strict=True).is_relative_to(directory.resolve()))
    public = archive._read(key, 16384)
    openssl = shutil.which("openssl")
    _require(openssl)
    with TemporaryDirectory() as temp:
        normalized = subprocess.run([openssl, "pkey", "-pubin", "-pubout"], check=True,
                                    input=public, capture_output=True, timeout=10, cwd=temp,
                                    env={"HOME": temp, "OPENSSL_CONF": os.devnull}).stdout
        copy = Path(temp) / "public.pem"
        archive._write(copy, normalized)
        archive._openssl(directory, copy, raw, signature=signature)
    obj = archive._json(raw)
    _require(type(obj) is dict and type(obj.get("schema")) is int and obj["schema"] == 1)
    return obj, normalized


def _ticket(ticket):
    _require(ticket.keys() == _TICKET and _hex(ticket["revision"]) and _hex(ticket["run"], 32)
             and canonical(ticket["request"]) == canonical(asdict(Scale())))
    window = ticket["window"]
    _require(type(window) is dict and window.keys() == {"start", "end"})
    _require(_time(window["start"]) < _time(window["end"]))
    expected = ticket["expected"]
    if expected is not None:
        _require(type(expected) is dict and expected.keys() == {"grant", "attempt", "writer", "auditID"}
                 and _hex(expected["grant"]) and _hex(expected["attempt"], 32)
                 and _hex(expected["writer"]) and type(expected["auditID"]) is str
                 and str(UUID(expected["auditID"])) == expected["auditID"])
    return expected


def _result(coverage="unknown", effect="unknown", *, writes=None, unmatched=None, code=None):
    return dict(coverage=coverage, target_effect=effect, target_health="unknown",
                accepted_responses=writes, unmatched_writes=unmatched, response_code=code,
                decision="hold" if effect == "unknown" else "reconciled")


def _scan(ticket, audit, pin, expected):
    _require(audit.keys() == {"schema", "ticket_sha256", "cluster", "window", "complete",
                              "lost", "count", "events"}
             and audit["ticket_sha256"] == pin and audit["cluster"] == _TARGET.cluster
             and audit["window"] == ticket["window"] and type(audit["complete"]) is bool
             and type(audit["lost"]) is int and audit["lost"] >= 0
             and type(audit["count"]) is int and audit["count"] >= 0
             and type(audit["events"]) is list and len(audit["events"]) <= 1000)
    events = audit["events"]
    if not audit["complete"] or audit["lost"] or len(events) != audit["count"]:
        return _result("gap")
    ids, matches = set(), []
    writes = unmatched = 0
    for i, event in enumerate(events, 1):
        _require(type(event) is dict and event.keys() == _EVENT
                 and type(event["seq"]) is int and type(event["auditID"]) is str
                 and str(UUID(event["auditID"])) == event["auditID"]
                 and event["stage"] == "ResponseComplete"
                 and event["verb"] in ("create", "update", "patch", "delete", "deletecollection")
                 and type(event["requestURI"]) is str and 0 < len(event["requestURI"]) <= 256
                 and re.fullmatch(r"/[a-zA-Z0-9./_-]+", event["requestURI"])
                 and _hex(event["writer"]) and _hex(event["body_sha256"])
                 and (event["attempt"] is None or _hex(event["attempt"], 32))
                 and type(event["dryRun"]) is bool and type(event["responseStatus"]) is dict
                 and event["responseStatus"].keys() == {"code"})
        code = event["responseStatus"]["code"]
        window = ticket["window"]
        _require(type(code) is int and 100 <= code <= 599
                 and _time(window["start"]) <= _time(event["stageTimestamp"]) < _time(window["end"]))
        if event["auditID"] in ids:
            return _result("duplicate")
        if event["seq"] != i:
            return _result("gap")
        ids.add(event["auditID"])
        matched = (expected is not None and event["verb"] == "patch" and not event["dryRun"]
                   and all(event[k] == expected[k] for k in ("attempt", "writer", "auditID"))
                   and event["body_sha256"] == _BODY_DIGEST and event["requestURI"] == _TARGET.path)
        if matched:
            matches.append(code)
        if not event["dryRun"] and 200 <= code < 300:
            writes += 1
            if not matched:
                unmatched += 1

    def result(effect="unknown", code=None):
        return _result("complete", effect, writes=writes, unmatched=unmatched, code=code)

    # Require a completely quiet window for the read-only case. A denied attempt
    # also violates that expectation. Never choose between competing requests.
    if expected is None and not events:
        return result("no_writes")
    if len(events) != 1 or len(matches) != 1:
        return result()
    code, = matches
    if code == 200:
        return result("applied", code)
    if code in (409, 429):
        return result("rejected", code)
    return result(code=code)


def reconcile(directory, *, ticket_key, audit_key, ticket_sha256, audit_sha256,
              grants=None, auditor=None):
    """Require the caller's trust anchors and revision pins. Never initiate a write.

    Passing a synthetic grant ledger and independent auditor also records an exact
    matching outcome there. The command-line interface is always read-only.
    """
    directory = Path(directory)
    _require(not directory.is_symlink() and directory.is_dir())
    ticket, source = _signed(directory, "ticket", ticket_key, ticket_sha256)
    audit, collector = _signed(directory, "audit", audit_key, audit_sha256)
    _require(source != collector)
    expected = _ticket(ticket)
    result = _scan(ticket, audit, ticket_sha256, expected)
    if grants is None and auditor is None:
        return result
    _require(grants is not None and auditor is not None and expected is not None
             and grants.scope == ("shop", "fixture"))
    digest = expected["grant"]
    row = grants.inspect(auditor, digest)
    code = result["response_code"]
    if (row["run"] != ticket["run"] or row["attempt"] != expected["attempt"]
            or not row["writer"] or sha256(row["writer"].encode()).hexdigest() != expected["writer"]
            or (result["target_effect"] == "unknown" and code is not None
                and (row["receipt"] not in (None, code) or row["reply"] not in (None, code)))):
        return _result("conflict")
    if result["target_effect"] in ("applied", "rejected"):
        # The writer may be finishing a callback after the initial inspection.
        if not grants.observe_settled(auditor, digest, row["attempt"], Scale(), code):
            return _result("conflict")
    return result


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    for name in ("ticket", "audit"):
        parser.add_argument("--" + name + "-key", type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = reconcile(**vars(args))
    except (ValueError, TypeError, OSError, KeyError, RuntimeError, subprocess.SubprocessError):
        result = _result()
    print(json.dumps(result, sort_keys=True))
    return 0 if result["decision"] == "reconciled" else 2


if __name__ == "__main__":
    raise SystemExit(main())
