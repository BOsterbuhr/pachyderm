"""Standalone, fixed PPS transform. No model, credentials, or executable input."""
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import sys
import time


_LIMIT = 2 << 20
_ID = re.compile("[0-9a-f]{32}")


def _encode(obj):
    data = (json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()
    if len(data) > _LIMIT:
        raise ValueError
    return data


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj


def _decode(data):
    if len(data) > _LIMIT:
        raise ValueError
    obj = json.loads(data.decode(), object_pairs_hook=_unique)
    if type(obj) is not dict:
        raise ValueError
    return obj


def _poll(receipt):
    body = _encode(receipt)
    deadline = time.monotonic() + 1200
    while (remaining := deadline - time.monotonic()) > 0:
        conn = HTTPConnection("pam-manager", 8081, timeout=min(remaining, 15))
        try:
            conn.request("POST", "/internal/datum", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 200:
                return _decode(response.read(_LIMIT + 1))
            if response.status != 202 and not 500 <= response.status < 600:
                raise ValueError
        except (OSError, HTTPException):
            # Manager restarts can interrupt a poll. Retry only the same receipt,
            # never generate another attempt or extend the original deadline.
            pass
        finally:
            conn.close()
        time.sleep(1)
    raise TimeoutError


def run(pipeline, root=Path("/pfs")):
    commit = os.environ["PACH_OUTPUT_COMMIT_ID"]
    if not _ID.fullmatch(commit) or os.environ["PACH_JOB_ID"] != commit:
        raise ValueError
    source = root / "p0" / "turn.json"
    # No work on an empty repository or a spec-only commit over old input.
    if os.environ.get("p0_COMMIT") != commit or not source.is_file():
        return
    with source.open("rb") as stream:
        payload = stream.read(_LIMIT + 1)
    packet = _decode(payload)
    attempt = packet.get("attempt_id")
    if type(attempt) is not str or not _ID.fullmatch(attempt) or _encode(packet) != payload:
        raise ValueError
    result = _poll(dict(attempt_id=attempt, pipeline=pipeline, commit=commit,
                        input_sha256=sha256(payload).hexdigest()))
    text = result.get("text")
    if type(text) is not str or not text.strip():
        raise ValueError
    out = root / "out"
    files = {"agent.json": _encode(result), "output.txt": text.encode()}
    digest = ""
    for name, data in files.items():
        (out / name).write_bytes(data)
        digest += sha256(data).hexdigest() + "  " + name + "\n"
    (out / "digest.txt").write_bytes(digest.encode())


if __name__ == "__main__":
    try:
        run(sys.argv[1])
    except Exception:
        # Never disclose input, response, environment or tracebacks to PPS logs.
        sys.exit(1)
