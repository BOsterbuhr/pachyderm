"""Standalone PPS transform. Only a new, matching turn can request a model result."""
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import sys
import time


_ID = re.compile(r"[a-f0-9]{32}")
_LIMIT = 2 << 20
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


def encode(value):
    data = (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
    if len(data) > _LIMIT:
        raise ValueError
    return data


def files(pipeline, marker, text, artifacts=None):
    if type(text) is not str or not text.strip():
        raise ValueError
    record = dict(pipeline=pipeline, turn=marker["turn"], commit=marker["commit"], text=text)
    output = {"agent.json": encode(record), "turn.json": encode(marker), "output.txt": text.encode()}
    if artifacts is not None:
        if type(artifacts) is not dict or len(artifacts) > 64:
            raise ValueError
        if any(type(k) is not str or not _NAME.fullmatch(k) or type(v) is not str
               for k, v in artifacts.items()):
            raise ValueError
        total = 0
        for name in sorted(artifacts):
            data = artifacts[name].encode()
            total += len(data)
            if total > 512 * 1024:
                raise ValueError
            output["artifacts/" + name] = data
    output["digest.txt"] = "".join(sha256(data).hexdigest() + "  " + name + "\n"
                                    for name, data in output.items()).encode()
    return output


def _poll(receipt):
    body = encode(receipt)
    deadline = time.monotonic() + 3600
    while (remaining := deadline - time.monotonic()) > 0:
        conn = HTTPConnection("pam-manager", 8081, timeout=min(remaining, 15))
        try:
            conn.request("POST", "/internal/chat-datum", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 200:
                raw = response.read(_LIMIT + 1)
                if len(raw) > _LIMIT:
                    raise ValueError
                result = json.loads(raw.decode())
                if result == {"skip": True}:
                    return None
                if (type(result) is not dict or result.keys() not in ({"text"}, {"text", "files"})
                        or ("files" in result and type(result["files"]) is not dict)):
                    raise ValueError
                return result
            if response.status != 202 and not 500 <= response.status < 600:
                raise ValueError
        except (HTTPException, OSError):
            # Poll the same request after transient failures. The Manager owns deduplication.
            pass
        finally:
            conn.close()
        time.sleep(1)
    raise TimeoutError


def _read(root, index):
    with (root / f"p{index}" / "turn.json").open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError
    obj = json.loads(raw.decode())
    if type(obj) is not dict or encode(obj) != raw:
        raise ValueError
    return obj


def run(pipeline, mode, count, root=Path("/pfs")):
    commit = os.environ["PACH_OUTPUT_COMMIT_ID"]
    if not _ID.fullmatch(commit) or commit != os.environ["PACH_JOB_ID"]:
        raise ValueError
    # The planner is a non-triggering input on the first fan-out. Its earlier
    # output is paired with the gate's fresh commit, never a spec-only update.
    first = 1 if mode == "gate" else 0
    if any(os.environ.get(f"p{i}_COMMIT") != commit for i in range(first, count)):
        return
    packet = _read(root, first)
    if packet.get("commit") != commit:
        return
    marker = {key: packet[key] for key in ("turn", "commit", "active")}
    turn, active = marker["turn"], marker["active"]
    if not _ID.fullmatch(turn) or type(active) is not list:
        raise ValueError
    if pipeline not in active:
        return
    if mode == "gate":
        plan = _read(root, 0)
        if plan.get("turn") != turn or plan.get("commit") != packet["planner_commit"]:
            return
    elif mode == "join":
        if any(_read(root, i) != marker for i in range(count)):
            raise ValueError
    elif mode != "planner":
        raise ValueError
    result = _poll(dict(pipeline=pipeline, commit=commit, turn=turn))
    if result is not None:
        if type(result) is str:
            result = {"text": result}
        output = files(pipeline, marker, result["text"], result.get("files"))
        if result.get("files"):
            (root / "out" / "artifacts").mkdir()
        for name, data in output.items():
            with (root / "out" / name).open("xb") as stream:
                stream.write(data)


if __name__ == "__main__":
    try:
        run(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except Exception:
        # Never log the datum, environment, model answer or raw upstream error.
        sys.exit(1)
