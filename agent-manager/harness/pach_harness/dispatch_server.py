"""Private dispatch RPCs. Each authenticated client has one role and one scope."""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import ssl
import sys


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ID = re.compile(r"[a-f0-9]{32}")
_SHA = re.compile(r"[a-f0-9]{64}")
_IDS = {"dispatch_id", "attempt_id", "input_commit", "spec_commit"}
_FIELDS = _IDS | {"schema", "tenant", "project", "packet_sha256"}
_LIMIT = 16 * 1024
_TIMEOUT = 5
_GRANTS = {
    "manager": {"bind", "release", "claim", "complete", "inspect"},
    "worker": {"register"},
    "observer": {"inspect"},
}
_ROUTES = {"/v1/" + name: name for operations in _GRANTS.values() for name in operations}
_POLICY_LIMIT = 1024 * 1024


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _reject_number(token):
    raise ValueError("Only integer numbers expected")


def _json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                      parse_float=_reject_number, parse_constant=_reject_number)


def _principals(path):
    # Reopen the configured name so atomic replacements of a mounted policy take effect.
    with path.open("rb") as stream:
        raw = stream.read(_POLICY_LIMIT + 1)
    if len(raw) > _POLICY_LIMIT:
        raise ValueError("Identity policy too large")
    policy = _json(raw)
    if (not isinstance(policy, dict) or policy.keys() != {"schema", "principals"}
            or type(policy["schema"]) is not int or policy["schema"] != 1
            or not isinstance(policy["principals"], list)):
        raise ValueError("Invalid identity policy")
    principals = {}
    for entry in policy["principals"]:
        if (not isinstance(entry, dict) or entry.keys() != {"sha256", "role", "tenant", "project"}
                or not _matches(_SHA, entry["sha256"]) or entry["sha256"] in principals
                or not isinstance(entry["role"], str) or entry["role"] not in _GRANTS
                or not all(_matches(_LABEL, entry[k]) for k in ("tenant", "project"))):
            raise ValueError("Invalid or duplicate principal")
        principals[entry["sha256"]] = (entry["role"], entry["tenant"], entry["project"])
    return principals


def _binding(value, scope):
    if (not isinstance(value, dict) or value.keys() != _FIELDS
            or type(value["schema"]) is not int or value["schema"] != 1
            or not all(_matches(_ID, value[key]) for key in _IDS)
            or not _matches(_SHA, value["packet_sha256"])):
        raise ValueError("Invalid binding")
    if (value["tenant"], value["project"]) != scope:
        raise PermissionError("Foreign dispatch scope")
    return value


def _arguments(raw, operation, scope):
    value = _json(raw)
    if operation in ("claim", "complete"):
        fields = {"binding", "reservation_id", "delivery_id"}
        if operation == "complete":
            fields.add("execution")
        if (not isinstance(value, dict) or value.keys() != fields
                or not _matches(_ID, value["reservation_id"]) or not _matches(_ID, value["delivery_id"])):
            raise ValueError("Invalid claim")
        args = (_binding(value["binding"], scope), value["reservation_id"], value["delivery_id"])
        if operation == "claim":
            return args
        if not isinstance(value["execution"], dict):
            raise ValueError("Missing execution record")
        return (*args, value["execution"])
    if operation != "release":
        return (_binding(value, scope),)
    if not isinstance(value, dict) or value.keys() != {"binding", "receipt"}:
        raise ValueError("Missing receipt")
    binding, receipt = _binding(value["binding"], scope), value["receipt"]
    if not isinstance(receipt, dict) or not _matches(_ID, receipt.get("reservation_id")):
        raise ValueError("Invalid reservation")
    echoed = {k: v for k, v in receipt.items() if k != "reservation_id"}
    if _binding(echoed, scope) != binding:
        raise ValueError("Mismatched receipt")
    return binding, receipt


class DispatchServer(HTTPServer):
    """Serialize short calls on the store's owning thread. No model work runs here."""

    def __init__(self, address, store, *, tenant=None, project=None, worker_sha256=None,
                 manager_sha256=None, identity_policy=None, tls_dir="/var/run/pam"):
        self.identity_policy = Path(identity_policy) if identity_policy is not None else None
        if self.identity_policy is not None:
            if (not self.identity_policy.is_absolute()
                    or any(v is not None for v in (tenant, project, worker_sha256, manager_sha256))):
                raise ValueError("Use an absolute policy path without legacy pins or scope")
            _principals(self.identity_policy)
        else:
            if not all(_matches(_LABEL, item) for item in (tenant, project)):
                raise ValueError("Invalid dispatch scope")
            if (not all(_matches(_SHA, pin) for pin in (worker_sha256, manager_sha256))
                    or worker_sha256 == manager_sha256):
                raise ValueError("Two distinct certificate pins required")
        self.scope = (tenant, project)
        self.worker, self.manager = worker_sha256, manager_sha256
        self.store = store
        directory = Path(tls_dir)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.verify_mode = ssl.CERT_REQUIRED
        self.tls.load_verify_locations(cafile=directory / "ca.crt")
        self.tls.load_cert_chain(directory / "tls.crt", directory / "tls.key")
        super().__init__(address, _Handler)

    def authorize(self, connection, operation):
        peer = connection.getpeercert(binary_form=True)
        if not peer:
            raise PermissionError()
        pin = hashlib.sha256(peer).hexdigest()
        if self.identity_policy is None:
            expected = self.worker if operation == "register" else self.manager
            if not hmac.compare_digest(pin, expected):
                raise PermissionError()
            return self.scope
        principal = _principals(self.identity_policy).get(pin)
        if principal is None:
            raise PermissionError()
        role, tenant, project = principal
        sans = connection.getpeercert().get("subjectAltName", ())
        uris = [value for kind, value in sans if kind == "URI"]
        if (operation not in _GRANTS[role]
                or uris != [f"spiffe://pam.local/{tenant}/{project}/{role}"]):
            raise PermissionError()
        return tenant, project

    def get_request(self):
        # An idle TCP peer must time out even before sending its TLS ClientHello.
        sock, address = super().get_request()
        with sock:
            sock.settimeout(_TIMEOUT)
            return self.tls.wrap_socket(sock, server_side=True), address

    def handle_error(self, request, client_address):
        print("Dispatch connection failed", file=sys.stderr)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log caller-supplied request lines, headers or payloads.

    def _reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, *args, **kwargs):
        self._reply(code, b'{"error":"request rejected"}')

    def do_POST(self):
        operation = _ROUTES.get(self.path)
        if not operation or self.requestline.split()[1] != self.path:
            return self.send_error(404)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                or len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,4}", lengths[0])):
            return self.send_error(400)
        if (len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            return self.send_error(415)
        size = int(lengths[0])
        if size > _LIMIT:
            return self.send_error(413)
        raw = self.rfile.read(size)
        if len(raw) != size:
            return self.send_error(400)
        try:
            scope = self.server.authorize(self.connection, operation)
        except (OSError, ValueError, RecursionError):
            return self.send_error(403)
        try:
            args = _arguments(raw, operation, scope)
        except PermissionError:
            return self.send_error(403 if self.server.identity_policy is not None else 400)
        except (ValueError, RecursionError):
            return self.send_error(400)
        try:
            result = getattr(self.server.store, operation)(*args)
        except ValueError:
            return self.send_error(409)
        except Exception:
            return self.send_error(500)
        try:
            body = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
        except (ValueError, TypeError, RecursionError):
            return self.send_error(500)
        if not isinstance(result, dict) or len(body) > _LIMIT:
            return self.send_error(500)
        self._reply(200, body)


def main():
    from .dispatch_store import DispatchStore

    policy = os.environ.get("PAM_IDENTITY_POLICY")
    if policy is not None:
        if not Path(policy).is_absolute():
            raise ValueError("An absolute policy path is required")
        settings = dict(identity_policy=policy)
    else:
        settings = dict(tenant=os.environ["PAM_TENANT"], project=os.environ["PAM_PROJECT"],
                        worker_sha256=os.environ["PAM_WORKER_SHA256"],
                        manager_sha256=os.environ["PAM_MANAGER_SHA256"])
    ledger_id = os.environ.get("PAM_LEDGER_ID")
    initialize = os.environ.get("PAM_LEDGER_INIT")
    ledger = {}
    if policy is not None or ledger_id is not None or initialize is not None:
        if not _matches(_ID, ledger_id) or initialize not in ("0", "1"):
            raise ValueError("A ledger ID and explicit initialization flag are required")
        ledger = dict(ledger_id=ledger_id, initialize=initialize == "1")
    if policy is not None:
        # Do not consume a one-time ledger initialization on a bad policy mount.
        _principals(Path(policy))
    backend = os.environ.get("PAM_DISPATCH_BACKEND", "sqlite")
    revision = os.environ.get("PAM_CONTROL_REVISION")
    if revision is not None and (backend != "postgres" or not _matches(_SHA, revision)):
        raise ValueError("Invalid native control configuration")
    if backend == "postgres" and policy is not None:
        from .postgres_config import dispatch_store
        store = dispatch_store(os.environ, _principals(Path(policy)), **ledger)
    elif backend == "sqlite" and not any(k.startswith("PAM_PG_") for k in os.environ):
        store = DispatchStore("/data/dispatch.sqlite", **ledger)
    else:
        raise ValueError("Incomplete or unsupported dispatch configuration")
    try:
        with DispatchServer(("0.0.0.0", 8443), store, **settings) as server:
            if revision is not None:
                from .postgres_control import PostgresControl
                from .companion_server import _Handler as ControlHandler

                class Combined(_Handler):
                    def do_POST(self):
                        if self.path.startswith("/control/"):
                            return ControlHandler.do_POST(self)
                        return super().do_POST()

                server.control = PostgresControl(store, revision)
                server.RequestHandlerClass = Combined
            server.serve_forever()
    finally:
        store.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Dispatch server unavailable") from None
