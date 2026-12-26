"""Private, single-scope dispatch RPCs. The worker can only reserve a prebound packet."""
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
_ROUTES = {"/v1/" + name: name for name in ("register", "bind", "release", "claim", "inspect")}


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _reject_number(token):
    raise ValueError("Only integer numbers expected")


def _binding(value, scope):
    if (not isinstance(value, dict) or value.keys() != _FIELDS
            or type(value["schema"]) is not int or value["schema"] != 1
            or (value["tenant"], value["project"]) != scope
            or not all(_matches(_ID, value[key]) for key in _IDS)
            or not _matches(_SHA, value["packet_sha256"])):
        raise ValueError("Invalid binding")
    return value


def _arguments(raw, operation, scope):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                       parse_float=_reject_number, parse_constant=_reject_number)
    if operation == "claim":
        if (not isinstance(value, dict) or value.keys() != {"binding", "reservation_id", "delivery_id"}
                or not _matches(_ID, value["reservation_id"]) or not _matches(_ID, value["delivery_id"])):
            raise ValueError("Invalid claim")
        return _binding(value["binding"], scope), value["reservation_id"], value["delivery_id"]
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

    def __init__(self, address, store, *, tenant, project, worker_sha256, manager_sha256,
                 tls_dir="/var/run/pam"):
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
        expected = self.server.worker if operation == "register" else self.server.manager
        peer = self.connection.getpeercert(binary_form=True)
        if not peer or not hmac.compare_digest(hashlib.sha256(peer).hexdigest(), expected):
            return self.send_error(403)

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
            args = _arguments(raw, operation, self.server.scope)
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

    store = DispatchStore("/data/dispatch.sqlite")
    try:
        with DispatchServer(("0.0.0.0", 8443), store,
                            tenant=os.environ["PAM_TENANT"], project=os.environ["PAM_PROJECT"],
                            worker_sha256=os.environ["PAM_WORKER_SHA256"],
                            manager_sha256=os.environ["PAM_MANAGER_SHA256"]) as server:
            server.serve_forever()
    finally:
        store.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Dispatch server unavailable") from None
