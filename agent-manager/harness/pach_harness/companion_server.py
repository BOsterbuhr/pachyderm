"""Local-only synthetic run control. Require pinned mTLS identities before dispatch."""
from hashlib import sha256
from pathlib import Path
import os
import re
import sys

from . import dispatch_server as rpc
from .companion import (Conflict, _FIELDS, _Parser, _ROUTES, _arguments, _encode, _port,
                        _require, _scope, _validate_result)
from .native_identity import Principal
from .run_control import ControlError, RunControl


class ControlServer(rpc.DispatchServer):
    def __init__(self, port, store, *, identity_policy, tls_dir):
        _require(type(port) is int and 0 <= port <= 65535 and identity_policy is not None)
        super().__init__(("127.0.0.1", port), store, identity_policy=identity_policy, tls_dir=tls_dir)
        self.RequestHandlerClass = _Handler

    def handle_error(self, request, client_address):
        print("Run control connection failed", file=sys.stderr)


class _Handler(rpc._Handler):
    def do_POST(self):
        operation = _ROUTES.get(self.path)
        if not operation or self.requestline.split()[1] != self.path:
            return self.send_error(404)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                or self.headers.get_all("Content-Type") != ["application/json"]
                or len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,4}", lengths[0])
                or int(lengths[0]) > rpc._LIMIT):
            return self.send_error(400)
        raw = self.rfile.read(int(lengths[0]))
        if len(raw) != int(lengths[0]):
            return self.send_error(400)
        try:
            status, body = _dispatch(self.server, self.connection, operation, rpc._json(raw))
            payload = _encode(body)
        except Conflict:
            return self.send_error(409)
        except PermissionError:
            return self.send_error(403)
        except (TypeError, ValueError, KeyError, RecursionError):
            return self.send_error(400)
        except Exception:
            return self.send_error(503)
        self._reply(status, payload)


def _dispatch(server, connection, operation, message):
    # Dispatch policy permits managers to write, and managers or observers to inspect.
    permission = "bind" if operation in ("submit", "suspend") else "inspect"
    try:
        scope = server.authorize(connection, permission)
    except (OSError, ValueError, RecursionError):
        raise PermissionError("denied") from None
    if _scope(message, operation) != scope:
        raise PermissionError("denied")
    peer = connection.getpeercert()
    uri, = (value for kind, value in peer["subjectAltName"] if kind == "URI")
    role = uri.rsplit("/", 1)[-1]
    pin = sha256(connection.getpeercert(binary_form=True)).hexdigest()
    principal = Principal(pin, *scope, role, "robot:" + role)
    return _handle(getattr(server, "control", server.store), principal, message)


def _handle(runs, principal, message):
    operation, arguments = message["operation"], message["args"]
    _arguments(operation, arguments)
    try:
        row = getattr(runs, operation)(principal, **arguments)
    except ControlError as exc:
        if str(exc) in ("denied", "missing"):
            raise PermissionError("denied") from None
        if str(exc) == "conflict":
            raise Conflict from None
        if str(exc) == "invalid":
            raise ValueError("Invalid control input") from None
        raise RuntimeError("Control state unavailable") from None
    if any(row.get(k, message[k]) != message[k] for k in ("tenant", "project")):
        raise PermissionError("Wrong run scope")
    result = {k: row[k] for k in _FIELDS}
    result.update(tenant=message["tenant"], project=message["project"])
    status = 200
    if operation == "export":
        result.update(status=row["status"], integrity="unsigned", target_effect="unknown")
        if result["status"] == "pending":
            status = 202
    _validate_result(operation, arguments, result, status)
    return status, dict({k: v for k, v in message.items() if k != "args"}, result=result)


def main(argv=None):
    os.umask(0o077)
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--identity-policy", type=Path, required=True)
    parser.add_argument("--tls-dir", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        port = _port(args.endpoint)
        _require(all(p.is_absolute() for p in (args.identity_policy, args.tls_dir, args.database)))
        rpc._principals(args.identity_policy)
        with ControlServer(port, RunControl(args.database), identity_policy=args.identity_policy,
                           tls_dir=args.tls_dir) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Run control unavailable. Check the listener and its private configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
