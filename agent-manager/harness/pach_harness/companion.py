"""Manage a scoped synthetic run through one explicitly selected local mTLS endpoint."""
import argparse
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import ssl
import sys
from uuid import uuid4

from .dispatch_server import _ID, _LABEL, _LIMIT, _SHA, _json, _matches

_ROUTES = {"/control/v1/" + op: op for op in ("submit", "inspect", "suspend", "export")}


class Conflict(RuntimeError):
    """The submission key or state conflicts with a previous request."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid run control arguments. See --help.")


def _require(condition):
    if not condition:
        raise ValueError("Invalid run control message")


def _port(endpoint):
    match = re.fullmatch(r"https://127\.0\.0\.1:([1-9][0-9]{0,4})", endpoint)
    _require(match and 1 <= int(match[1]) <= 65535)
    return int(match[1])


def _encode(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    _require(len(raw) <= _LIMIT)
    return raw


def _exchange(endpoint, tls_dir, operation, message):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cafile=tls_dir / "ca.crt")
    context.load_cert_chain(tls_dir / "tls.crt", tls_dir / "tls.key")
    client = HTTPSConnection("127.0.0.1", _port(endpoint), context=context, timeout=10)
    try:
        client.request("POST", "/control/v1/" + operation, body=_encode(message),
                       headers={"Content-Type": "application/json"})
        with client.getresponse() as reply:
            if reply.status == 403:
                raise PermissionError("denied")
            if reply.status == 409:
                raise Conflict
            _require(reply.status == 200 or (operation == "export" and reply.status == 202))
            lengths = reply.headers.get_all("Content-Length", [])
            _require(reply.headers.get_all("Content-Type") == ["application/json"]
                     and not {"transfer-encoding", "content-encoding"} & {k.lower() for k in reply.headers}
                     and len(lengths) == 1 and re.fullmatch("[1-9][0-9]{0,4}", lengths[0])
                     and int(lengths[0]) <= _LIMIT)
            raw = reply.read(_LIMIT + 1)
            _require(len(raw) == int(lengths[0]))
            return reply.status, _json(raw)
    finally:
        client.close()


def _scope(message, operation):
    _require(type(message) is dict and message.keys() == {"schema", "operation", "request_id",
                                                         "tenant", "project", "args"}
             and type(message["schema"]) is int and message["schema"] == 1
             and message["operation"] == operation and _matches(_ID, message["request_id"])
             and all(_matches(_LABEL, message[k]) for k in ("tenant", "project"))
             and type(message["args"]) is dict)
    return message["tenant"], message["project"]


def _write_export(path, result):
    # Install one complete file without overwriting an existing export or following a symlink.
    temporary = path.with_name(".pam-" + uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_encode(result) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        temporary.unlink()


def _invoke(endpoint, tls_dir, tenant, project, operation, arguments):
    header = dict(schema=1, operation=operation, tenant=tenant, project=project, request_id=uuid4().hex)
    message = dict(header, args=arguments)
    _scope(message, operation)
    _require(operation in _ROUTES.values() and tls_dir.is_absolute())
    _port(endpoint)
    _arguments(operation, arguments)
    status, reply = _exchange(endpoint, tls_dir, operation, message)
    _require(type(reply) is dict and reply.keys() == header.keys() | {"result"}
             and _encode({k: reply[k] for k in header}) == _encode(header))
    result = reply["result"]
    _validate_result(operation, arguments, result, status)
    _require((result["tenant"], result["project"]) == (tenant, project))
    return result


def _arguments(operation, args):
    _require(operation in _ROUTES.values())
    if operation == "submit":
        _require(args.keys() == {"key", "goal", "revision", "budget"}
                 and type(args["key"]) is str and re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args["key"])
                 and type(args["goal"]) is str and 0 < len(args["goal"].encode()) <= 500
                 and args["goal"].isprintable() and args["goal"].strip()
                 and _matches(_SHA, args["revision"])
                 and type(args["budget"]) is int and 1 <= args["budget"] <= 100)
    else:
        _require(args.keys() == {"run_id"} and _matches(_ID, args["run_id"]))


_FIELDS = {"run_id", "revision", "state", "budget", "remaining"}


def _validate_result(operation, arguments, result, status):
    fields = _FIELDS | {"tenant", "project"}
    if operation == "export":
        fields |= {"status", "integrity", "target_effect"}
    _require(type(result) is dict and result.keys() == fields
             and _matches(_ID, result["run_id"])
             and _matches(_SHA, result["revision"])
             and result["state"] in ("active", "suspended", "completed", "held")
             and type(result["budget"]) is int and 1 <= result["budget"] <= 100
             and type(result["remaining"]) is int and 0 <= result["remaining"] <= result["budget"])
    if operation == "submit":
        _require(all(result[k] == arguments[k] for k in ("revision", "budget")))
    else:
        _require(result["run_id"] == arguments["run_id"])
    if operation == "suspend":
        _require(result["state"] == "suspended")
    if operation == "export":
        _require(result["integrity"] == "unsigned" and result["target_effect"] == "unknown"
                 and (result["state"] == "completed") == (result["status"] == "ready")
                 and (status, result["status"]) in ((202, "pending"), (200, "ready")))
    else:
        _require(status == 200)


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--endpoint", required=True, help="https://127.0.0.1:PORT")
    parser.add_argument("--tls-dir", type=Path, required=True, help="Absolute directory with this client's TLS files")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--project", required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    submit = commands.add_parser("submit", allow_abbrev=False, help="Submit a bounded synthetic run")
    submit.add_argument("--key", required=True)
    submit.add_argument("--revision", required=True)
    submit.add_argument("--goal", required=True)
    submit.add_argument("--budget", type=int, required=True)
    for name in ("inspect", "suspend", "export"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("run_id")
        if name == "export":
            command.add_argument("--output", type=Path, required=True, help="Fresh local path for a ready export")
    opts = parser.parse_args(argv)
    try:
        arguments = (dict(key=opts.key, revision=opts.revision, goal=opts.goal, budget=opts.budget)
                     if opts.operation == "submit" else dict(run_id=opts.run_id))
        result = _invoke(opts.endpoint, opts.tls_dir, opts.tenant, opts.project, opts.operation, arguments)
        if opts.operation == "export" and result["status"] == "ready":
            _write_export(opts.output, result)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Conflict:
        print("Run conflict. Check the original key and state before retrying.", file=sys.stderr)
    except PermissionError:
        print("Access denied. Check the client identity and scope.", file=sys.stderr)
    except FileExistsError:
        print("Export destination exists. No file was replaced.", file=sys.stderr)
    except (ValueError, TypeError, KeyError, OSError, HTTPException, RecursionError):
        print("Run control unavailable. Check scope and inspect prior work before retrying.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Interrupted. Check the original run before retrying.", file=sys.stderr)
        return 130
    return 2


if __name__ == "__main__":
    sys.exit(main())
