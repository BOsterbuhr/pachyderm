"""Trusted PPS transform. Inputs and responses are JSON data, never code."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import sys
import time


PORT = 18675
LIMIT = 2 << 20
TIMEOUT = 1200
_ID = re.compile("[0-9a-f]{32}")
_ROLE = re.compile("[a-z]{1,32}")


def require(value):
    if not value:
        raise ValueError("Invalid worker packet.")


def encode(obj):
    raw = (json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()
    require(len(raw) <= LIMIT)
    return raw


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(raw):
    require(len(raw) <= LIMIT)
    obj = json.loads(raw.decode(), object_pairs_hook=_unique)
    require(isinstance(obj, dict))
    return obj


def send(conn, obj):
    raw = encode(obj)
    conn.sendall(len(raw).to_bytes(4, "big") + raw)


def receive(conn, deadline, check=lambda: None):
    def read(size):
        result = bytearray()
        while len(result) < size:
            check()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            conn.settimeout(min(.5, left))
            try:
                part = conn.recv(min(65536, size - len(result)))
            except socket.timeout:
                continue
            if not part:
                raise EOFError
            result.extend(part)
        return bytes(result)
    size = int.from_bytes(read(4), "big")
    require(0 < size <= LIMIT)
    return decode(read(size))


def valid_node(node, tid):
    require(isinstance(node, dict) and node["id"].startswith(tid + ":"))
    require(isinstance(node["text"], str) and node["text"].strip())


def merge(root, count, cid, commit):
    header, outputs = None, {}
    for i in range(count):
        # Changing a pipeline spec may cause a job against a previous input.
        # Fence that job before it can contact an agent, including at fan-in.
        if os.environ[f"p{i}_COMMIT"] != commit:
            return None
        with (root / f"p{i}" / "turn.json").open("rb") as stream:
            packet = decode(stream.read(LIMIT + 1))
        if packet.get("commit") != commit:
            return None
        require(packet["id"] == cid and _ID.fullmatch(packet["turn_id"]))
        roles = packet["active"]
        require(type(roles) is list and all(_ROLE.fullmatch(r) for r in roles) and len(set(roles)) == len(roles))
        incoming = packet.pop("outputs")
        require(type(incoming) is dict)
        if header is not None:
            require(encode(header) == encode(packet))
        header = packet
        for name, node in incoming.items():
            require(name in roles)
            valid_node(node, packet["turn_id"])
            require(name not in outputs or encode(outputs[name]) == encode(node))
            outputs[name] = node
        require(len(outputs) <= len(roles))
    return dict(header, outputs=outputs)


def write_result(out, packet, role, node):
    valid_node(node, packet["turn_id"])
    packet["outputs"][role] = node
    files = {"agent.json": encode(node), "turn.json": encode(packet), "output.txt": node["text"].encode()}
    digest = ""
    for name, data in files.items():
        (out / name).write_bytes(data)
        digest += sha256(data).hexdigest() + "  " + name + "\n"
    (out / "digest.txt").write_bytes(digest.encode())


def serve(out, packet, role):
    identity = dict(id=packet["id"], role=role, commit=packet["commit"])
    deadline = time.monotonic() + TIMEOUT
    with socket.create_server(("127.0.0.1", PORT), backlog=1) as server:
        server.settimeout(TIMEOUT)
        conn, _ = server.accept()
        with conn:
            require(receive(conn, min(deadline, time.monotonic() + 15)) == identity)
            conn.settimeout(15)
            send(conn, dict(identity=identity, packet=packet))
            result = receive(conn, deadline)
            require(result["identity"] == identity)
            write_result(out, packet, role, result["node"])
            conn.settimeout(15)
            send(conn, dict(saved=identity))


def run(cid, role, count, root=Path("/pfs")):
    commit = os.environ["PACH_OUTPUT_COMMIT_ID"]
    require(_ID.fullmatch(cid) and _ROLE.fullmatch(role) and 1 <= count <= 16)
    require(_ID.fullmatch(commit) and os.environ["PACH_JOB_ID"] == commit)
    out = root / "out"
    packet = merge(root, count, cid, commit)
    if packet is None:
        (out / "turn.json").write_bytes(encode({"inactive": True}))
    elif role not in packet["active"]:
        (out / "turn.json").write_bytes(encode(packet))
    else:
        require(role not in packet["outputs"])
        serve(out, packet, role)


if __name__ == "__main__":
    try:
        run(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except Exception:
        # No request, environment, response or traceback in PPS logs.
        sys.exit(1)
