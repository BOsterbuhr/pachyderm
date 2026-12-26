"""Loopback-only HTTP transport for one operator's interactive harness."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets

from .chat_store import ChatError
from .models import parse_json

_WEB = Path(__file__).with_name("chat_web")
_FILES = {"/": ("index.html", "text/html"), "/chat.css": ("chat.css", "text/css"),
          "/chat.js": ("chat.js", "text/javascript")}
_CONVERSATION = re.compile(r"/api/conversations/([a-f0-9]{32})(/stop)?")


class ChatHTTP(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port, chat):
        self.chat = chat
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    def handle_error(self, request, client_address):
        # Never expose prompts, headers or upstream replies in terminal logs.
        pass


class Handler(BaseHTTPRequestHandler):
    timeout = 8
    server_version = "PAM"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(code)
        for header, value in {
            "Content-Type": content_type + "; charset=utf-8", "Content-Length": str(len(body)),
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                                       "form-action 'none'; frame-ancestors 'none'",
        }.items():
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(body)

    def _single(self, key, default=None):
        values = self.headers.get_all(key, [])
        if len(values) > 1:
            raise PermissionError
        return values[0] if values else default

    def _body(self):
        if "Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers:
            raise ValueError
        lengths = self.headers.get_all("Content-Length", [])
        if self.command == "GET":
            if lengths not in ([], ["0"]):
                raise ValueError
            return None
        if (len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,4}", lengths[0])
                or int(lengths[0]) > 32768 or len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            raise ValueError
        size = int(lengths[0])
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError
        body = parse_json(raw.decode())
        if type(body) is not dict:
            raise ValueError
        return body

    def _handle(self):
        server = self.server
        try:
            if (self._single("Host") != server.origin[7:]
                    or self._single("Sec-Fetch-Site", "none") not in ("same-origin", "none")
                    or self._single("Origin", server.origin if self.command == "GET" else None) != server.origin):
                raise PermissionError
            if self.command == "GET" and self.path in _FILES:
                name, mime = _FILES[self.path]
                return self._send(200, (_WEB / name).read_bytes(), mime)
            if not self.path.startswith("/api/"):
                return self._send(404, {"error": "Unknown path."})
            token = self._single("X-Pam-Chat", "")
            if not token.isascii() or not hmac.compare_digest(token, server.token):
                raise PermissionError
            body = self._body()
        except PermissionError:
            return self._send(403, {"error": "Open the current chat link from your terminal."})
        except (ValueError, TypeError, RecursionError, OSError):
            return self._send(400, {"error": "Invalid request."})
        route = _CONVERSATION.fullmatch(self.path)
        try:
            if body is None and self.path == "/api/state":
                data = server.chat.state()
            elif body is not None and self.path == "/api/turns":
                data = server.chat.submit(body)
            elif route and body is None and not route[2]:
                data = server.chat.detail(route[1])
            elif route and body is not None and route[2]:
                data = server.chat.stop(route[1], body)
            else:
                return self._send(404, {"error": "Unknown path."})
        except ChatError as error:
            return self._send(409, {"error": str(error)})
        except Exception:
            return self._send(503, {"error": "Chat is unavailable. Check the harness and refresh."})
        self._send(200, data)

    do_GET = do_POST = _handle
