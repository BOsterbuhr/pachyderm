"""Disjoint Console, data-only PPS and mutually authenticated manager listeners."""
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread

from .chat_adapter import decode
from .platform_config import CONFIG
from .platform_model import HUMAN, CLIENT, Rejected
from .platform_service import PRIVATE

WEB = Path(__file__).with_name("platform_web")
ASSETS = {
    "": ("index.html", "text/html"),
    "style.css": ("style.css", "text/css"),
    "app.js": ("app.js", "text/javascript"),
    "session.js": ("session.js", "text/javascript"),
    "launch.js": ("launch.js", "text/javascript"),
}


def reviewer(token):
    """Validate the actual browser session and its current project grant."""
    if not re.fullmatch("[a-f0-9]{32}", token):
        return False
    with TemporaryDirectory() as home:
        source = (PRIVATE / "config").read_bytes()
        config = CONFIG.publisher(source) if CONFIG.portable else json.loads(source)
        config["v2"]["contexts"]["pam"]["session_token"] = token
        path = Path(home) / "config"
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(config))

        def auth(*args):
            return subprocess.run(["/usr/local/bin/pachctl", "--no-color", "auth", *args],
                                  env={"HOME": home, "PACH_CONFIG": str(path)}, cwd=home, input=b"",
                                  check=True, capture_output=True, timeout=5).stdout.decode().splitlines()

        identity = auth("whoami")
        if not identity or identity[0] != f'You are "{HUMAN}"':
            return False
        acl = auth("get", "project", CONFIG.project)
        prefix = HUMAN + ": ["
        return any(line.startswith(prefix) and line.endswith("]") and "projectViewer" in line[len(prefix):-1].split()
                   for line in acl)


def console_denial(origin, token):
    """Keep transient verification failures distinct from a stale browser login."""
    if origin != CONFIG.origin:
        return 403, "origin_mismatch"
    if not re.fullmatch("[a-f0-9]{32}", token):
        return 401, "session_expired"
    try:
        return None if reviewer(token) else (403, "reviewer_required")
    except subprocess.CalledProcessError as exc:
        # Pachyderm distinguishes an expired stored token from a missing token.
        messages = (b"provided auth token is corrupted or has expired", b"token expiration is in the past")
        if any(message in (exc.stderr or b"") for message in messages):
            return 401, "session_expired"
        return 503, "verification_unavailable"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return 503, "verification_unavailable"


class HTTP(ThreadingHTTPServer):
    def handle_error(self, request, address):
        # Never copy request data into the pod log.
        pass

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(10)
        return conn, address


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, mime="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "form-action 'none'; base-uri 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.server.server_port == 8081 and self.path == "/health":
            return self.send(200, {"ok": True})
        if self.server.server_port == 8080 and self.path.startswith("/manager/"):
            key = self.path.split("?")[0][9:]
            if key == "config.js":
                script = "window.PAM_CONFIG = " + json.dumps(CONFIG.browser()) + ";\n"
                return self.send(200, script.encode(), "text/javascript")
            if key in ASSETS:
                name, mime = ASSETS[key]
                return self.send(200, (WEB / name).read_bytes(), mime)
        self.send(404, {})

    def do_POST(self):
        port, manager = self.server.server_port, self.server.manager
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (not 0 < length <= 131072 or self.headers.get_content_type() != "application/json"
                    or "Transfer-Encoding" in self.headers):
                return self.send(400, {})
            body = decode(self.rfile.read(length))
            if port == 8081 and self.path in ("/internal/datum", "/internal/chat-datum"):
                result = manager.datum(body) if self.path == "/internal/datum" else manager.chats.datum(body)
                return self.send(202 if result is None else 200, result or {})
            if port == 8080 and self.path == "/manager/api":
                denied = console_denial(self.headers.get("Origin"), self.headers.get("authn-token", ""))
                if denied:
                    status, code = denied
                    return self.send(status, {"code": code, "error": "Console access could not be verified."})
                actor = HUMAN
            elif port == 8082:
                pin = sha256(self.connection.getpeercert(binary_form=True)).hexdigest()
                if pin == self.server.pins["worker"] and self.path in ("/claim", "/check", "/complete", "/abandon"):
                    return self.send(200, manager.worker(self.path, body))
                if pin == self.server.pins["manager"] and self.path == "/audit":
                    return self.send(200, manager.audit(body))
                if pin != self.server.pins["manager"] or self.path != "/api":
                    return self.send(403, {})
                actor = CLIENT
            else:
                return self.send(404, {})
            if type(body.get("action")) is not str or type(body.get("args")) is not dict:
                raise ValueError
            return self.send(200, manager.api(actor, body["action"], body["args"]))
        except Rejected as exc:
            self.send(409 if port == 8081 else 200, {"error": str(exc)})
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            self.send(400, {"error": "Invalid request."})


def serve(manager):
    for port in (8080, 8081, 8082):
        server = HTTP(("", port), Handler)
        server.manager = manager
        if port == 8082:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_cert_chain(PRIVATE / "tls.crt", PRIVATE / "tls.key")
            ctx.load_verify_locations(PRIVATE / "ca.crt")
            server.pins = json.loads((PRIVATE / "pins").read_bytes())
            server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        Thread(target=server.serve_forever, daemon=True).start()
