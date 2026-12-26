"""Standalone PPS transform. Register one prebound dispatch and emit its receipt."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile


_TASK = Path("/pfs/tasks/task.json")
_OUT = Path("/pfs/out")
_MOUNT = Path("/var/run/pam")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ENDPOINT = rf"https://({_LABEL}\.{_LABEL}\.svc(?:\.cluster\.local)?):8443"
_LIMIT = 4096


def _require(ok):
    if not ok:
        raise ValueError("Invalid registration")


def _hex(value, size=32):
    _require(isinstance(value, str) and re.fullmatch(rf"[a-f0-9]{{{size}}}", value))
    return value


def _encode(obj):
    return json.dumps(obj, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _decode(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(obj, dict) and type(obj.get("schema")) is int and obj["schema"] == 1)
    return obj


def _binding():
    tenant, project = os.environ["PAM_TENANT"], os.environ["PAM_PROJECT"]
    _require(re.fullmatch(_LABEL, tenant) and re.fullmatch(_LABEL, project))
    # PPS pins the worker to a pipeline revision. A secret mount can change
    # independently of that revision while a datum is being retried.
    _require(os.environ["PPS_PROJECT_NAME"] == project)
    _require(os.environ["PPS_PIPELINE_NAME"] == "review-notes")
    spec = _hex(os.environ["PPS_SPEC_COMMIT"])
    # The single tasks input drives this commit set. Reject other triggers.
    commit = _hex(os.environ["tasks_COMMIT"])
    _require(os.environ["PACH_OUTPUT_COMMIT_ID"] == commit)
    with _TASK.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    _require(len(raw) <= _LIMIT)
    packet = _decode(raw)
    _require(set(packet) == {"schema", "tenant", "project", "dispatch_id", "attempt_id", "task_sha256"})
    _require(packet["tenant"] == tenant and packet["project"] == project and raw == _encode(packet))
    _hex(packet["task_sha256"], 64)
    return {
        "schema": 1, "tenant": tenant, "project": project,
        "dispatch_id": _hex(packet["dispatch_id"]), "attempt_id": _hex(packet["attempt_id"]),
        "input_commit": commit, "spec_commit": spec,
        "packet_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _register(host, binding):
    # Trust only the mounted CA. A direct connection ignores proxy settings
    # and never follows redirects. PPS owns redelivery after a lost reply.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(_MOUNT / "ca.crt"))
    context.load_cert_chain(str(_MOUNT / "tls.crt"), str(_MOUNT / "tls.key"), password=b"")
    connection = http.client.HTTPSConnection(host, 8443, context=context, timeout=10)
    try:
        connection.request("POST", "/v1/register", _encode(binding),
                           {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            _require(response.status == 200)
            raw = response.read(_LIMIT + 1)
            _require(len(raw) <= _LIMIT and response.length in (None, 0))
    finally:
        connection.close()

    receipt = _decode(raw)
    reservation = _hex(receipt.get("reservation_id"))
    _require(receipt == {**binding, "reservation_id": reservation})
    return _encode(receipt)


def _publish(data):
    tmp = tempfile.NamedTemporaryFile(dir=_OUT, delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, _OUT / "receipt.json")
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def main():
    try:
        endpoint = re.fullmatch(_ENDPOINT, os.environ["PAM_ENDPOINT"])
        _require(endpoint)
        _publish(_register(endpoint[1], _binding()))
    except Exception:
        # PPS captures stderr. Do not expose packet, service or credential details.
        print("Dispatch registration failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
