"""Read-only loopback Console for certificate-bound synthetic pilot observers."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys

from . import console, dispatch_server, native_console, native_dispatch, pach_auth


_DENIED = b'{"error":"review unavailable"}'
_FIELDS = ("seq", "at", "agent_id", "kind", "tool", "summary", "detail")
_PAGE_SIZE = 32
_POLL = """
(() => {
  const {version, run_id} = JSON.parse(document.getElementById("snapshot").textContent);
  let timer, closed = false, active = false;
  function clear() {
    closed = true;
    clearTimeout(timer);
    document.documentElement.replaceChildren(document.createElement("body"));
    document.body.textContent = "Review unavailable. Reload to check access.";
  }
  async function poll() {
    if (closed || active || document.hidden) return;
    active = true;
    clearTimeout(timer);
    try {
      const response = await fetch("/events?after=" + version, {
        credentials: "same-origin", cache: "no-store", redirect: "error",
        signal: AbortSignal.timeout(30000)
      });
      if (!response.ok) throw new Error();
      const update = await response.json();
      if (closed) return;
      if (update.run_id !== run_id || update.version !== version) {
        clear();
        location.reload();
        return;
      }
      document.body.hidden = document.hidden;
      timer = setTimeout(poll, 15000);
    } catch { clear(); }
    finally { active = false; }
  }
  window.addEventListener("pagehide", clear);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) document.body.hidden = true;
    else poll();
  });
  document.body.hidden = document.hidden;
  timer = setTimeout(poll, 15000);
})();
"""


def _page(html):
    # Edit only trusted template sections. Never interpolate data into executable JS.
    marker = '<script type="application/json" id="snapshot">'
    head, delim, body = html.partition(marker)
    original = f"<script>{console._SCRIPT}</script>"
    digest = "script-src 'sha256-" + console._hash(console._SCRIPT) + "'"
    if not delim or head.count(digest) != 1 or body.count(original) != 1:
        raise ValueError("unknown_template")
    script = "(() => {\n" + console._SCRIPT + "\n})();\n" + _POLL
    head = head.replace(digest, "connect-src 'self'; script-src 'sha256-" + console._hash(script) + "'")
    head = head.replace("<body>", "<body hidden>", 1)
    head = head.replace("Read-only offline snapshot", "Read-only review")
    head = head.replace("No live cluster connection", "Access checked on each poll")
    head = head.replace("This offline copy remains readable if access changes.",
                        "Access is checked every 15 seconds while this page is visible.")
    head = head.replace("explore this offline snapshot", "view this review")
    return (head + delim + body.replace(original, f"<script>{script}</script>")).encode()


def _route(path):
    if path == "/":
        return None
    match = re.fullmatch(r"/events(?:\?after=(0|[1-9][0-9]{0,2}))?", path)
    if not match:
        raise ValueError("unknown_route")
    return int(match[1] or 0)


def _events(view, after):
    rows = view["events"][:_PAGE_SIZE]
    events = [{k: row[k] for k in _FIELDS if k in row} for row in rows]
    result = dict(run_id=view["run_id"], version=view["version"], after=after, next=after + len(rows),
                  events=events, target_effect="unknown")
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()


class ViewServer(dispatch_server.DispatchServer):
    """Use the existing mutual TLS listener and identity policy, with GET-only handlers."""

    def __init__(self, port, runtime, *, tls_dir, identity_policy, reviewer_cert,
                 peer_cert=None, host_step=False):
        if (type(port) is not int or not 0 <= port <= 65535 or type(host_step) is not bool
                or not all(p.is_absolute() for p in (runtime, tls_dir, identity_policy, reviewer_cert))):
            raise ValueError("invalid_view_config")
        native_console._owned(identity_policy, stat.S_ISREG, 0o600)
        approved = dispatch_server._principals(identity_policy)
        self._profiles = {}
        for name, path in (("reviewer", reviewer_cert), ("peer", peer_cert)):
            if path is None:
                continue
            if not path.is_absolute():
                raise ValueError("invalid_certificate_path")
            pin = sha256(ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))).hexdigest()
            role, tenant, project = approved[pin]
            if (pin in self._profiles or (role, tenant) != ("observer", "synthetic")
                    or not native_dispatch._TREE.fullmatch(project)):
                raise ValueError("invalid_observer")
            self._profiles[pin] = (project, name)
        if self._profiles.keys() != approved.keys():
            raise ValueError("unassigned_certificate")
        self._runtime, self._host_step = runtime, host_step
        super().__init__(("127.0.0.1", port), None, identity_policy=identity_policy, tls_dir=tls_dir)
        self.RequestHandlerClass = _Handler
        self.tls.options |= ssl.OP_NO_TICKET
        self.tls.num_tickets = 0

    def _observer(self, connection):
        native_console._owned(self.identity_policy, stat.S_ISREG, 0o600)
        scope = self.authorize(connection, "inspect")
        pin = sha256(connection.getpeercert(binary_form=True)).hexdigest()
        project, name = self._profiles[pin]
        # The shared inspect permission also covers managers. Require the observer URI.
        sans = connection.getpeercert().get("subjectAltName", ())
        if (scope != ("synthetic", project) or [v for k, v in sans if k == "URI"] !=
                [f"spiffe://pam.local/synthetic/{project}/observer"]):
            raise PermissionError
        return project, name

    def read(self, connection, path):
        project, name = self._observer(connection)
        after = _route(path)
        feed, run, token = native_console._reader(self._runtime, project, name, host_step=self._host_step)
        if after is None:
            kind, raw = "text/html", _page(feed.console(run, token))
        else:
            kind, raw = "application/json", _events(feed.read(run, token, after=after), after)
        if (not 0 < len(raw) <= 1 << 20 or token.encode() in raw
                or self._observer(connection) != (project, name)):
            raise PermissionError
        return kind, raw

    def handle_error(self, request, client_address):
        print("Review connection failed.", file=sys.stderr)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No paths, credentials, caller headers or response data in logs.

    def _reply(self, code, kind, body):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, *args, **kwargs):
        self._reply(403, "application/json", _DENIED)

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (self.requestline.split()[1] != self.path or self.headers.get_all("Host") != [host]
                or self.headers.get_all("Origin", []) not in ([], ["https://" + host])
                or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["none"], ["same-origin"])
                or any(k in self.headers for k in ("Transfer-Encoding", "Content-Length",
                                                   "Content-Encoding", "Expect", "Authorization", "Upgrade"))):
            return self.send_error()
        try:
            kind, body = self.server.read(self.connection, self.path)
        except Exception:
            return self.send_error()
        self._reply(200, kind, body)


def main(argv=None):
    os.umask(0o077)
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    for flag in ("runtime", "tls-dir", "identity-policy", "reviewer-cert", "peer-cert"):
        parser.add_argument("--" + flag, type=Path, required=flag != "peer-cert")
    parser.add_argument("--host-step", action="store_true")
    parser.add_argument("--port", type=int, default=18448)
    args = parser.parse_args(argv)
    try:
        if args.port == 0:
            raise ValueError
        with ViewServer(**vars(args)) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Review unavailable. Check the listener and private configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
