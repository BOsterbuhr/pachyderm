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
from urllib.parse import unquote_plus

from . import console, dispatch_server, native_console, native_dispatch, pach_auth


_DENIED = b'{"error":"review unavailable"}'
_FIELDS = ("seq", "at", "agent_id", "kind", "tool", "summary", "detail")
_PAGE_SIZE = 32
_SEARCH_STYLE = """
#event-search {padding-bottom:0; gap:10px; justify-content:flex-start}
#event-search span {font-weight:600; color:var(--ink)}
#event-search input {font:inherit; color:var(--ink); width:15em; min-width:0; flex:1;
  height:36px; padding:6px 10px; border:1px solid #a9bac7; border-radius:7px; cursor:text}
.empty button {color:var(--accent); text-decoration:underline; text-underline-offset:3px}
"""
_SEARCH = """
// Filter only the redacted decision log already fetched for this reader. No query history.
const search = el("label", "tools");
search.id = "event-search";
const query = el("input");
query.type = "search";
query.maxLength = 80;
query.autocomplete = "off";
query.placeholder = "Agent, tool or public text";
query.setAttribute("aria-controls", "records");
search.append(el("span", "", "Search events"), query);
get("views").after(search);
const events = data.events;
function syncFilters() {
  search.hidden = view !== "events";
  if (search.hidden || (!query.value.trim() && !get("decisions").checked)) return;
  const empty = get("records").querySelector(".empty");
  if (!empty) return;
  const reset = el("button", "", "Clear filters.");
  reset.type = "button";
  reset.addEventListener("click", () => {
    query.value = "";
    get("decisions").checked = false;
    filterEvents();
    query.focus();
  });
  empty.setAttribute("role", "status");
  empty.replaceChildren("No matches. ", reset);
}
function filterEvents() {
  const term = query.value.trim().toLowerCase();
  data.events = events.filter(row => [row.agent_id, nameFor(row), row.tool, row.kind, row.summary, row.detail]
    .some(text => text?.toLowerCase().includes(term)));
  refresh();
  syncFilters();
}
query.addEventListener("input", filterEvents);
get("views").addEventListener("click", syncFilters);
get("tree").addEventListener("click", syncFilters);
get("decisions").addEventListener("change", syncFilters);
"""
_POLL = """
(() => {
  const {version, run_id} = JSON.parse(document.getElementById("snapshot").textContent);
  let timer, closed = false, active = null;
  function cancel() {
    clearTimeout(timer);
    active?.abort();
    active = null;
  }
  function clear() {
    if (closed) return;
    closed = true;
    cancel();
    document.documentElement.replaceChildren(document.createElement("body"));
    document.body.textContent = "Review unavailable. Reload to check access.";
  }
  async function poll() {
    if (closed || active || document.hidden) return;
    clearTimeout(timer);
    const request = new AbortController();
    active = request;
    const deadline = setTimeout(() => { if (active === request) clear(); }, 30000);
    try {
      const response = await fetch("/events?after=" + version, {
        credentials: "same-origin", cache: "no-store", redirect: "error",
        signal: request.signal
      });
      if (active !== request) return;
      if (!response.ok) throw new Error();
      const update = await response.json();
      if (active !== request) return;
      if (update.run_id !== run_id || update.version !== version) {
        clear();
        location.reload();
        return;
      }
      if (update.after !== version || update.next !== version || update.target_effect !== "unknown"
          || !Array.isArray(update.events) || update.events.length) throw new Error();
      document.body.hidden = document.hidden;
      timer = setTimeout(poll, 15000);
    } catch {
      if (active === request) clear();
    } finally {
      clearTimeout(deadline);
      if (active === request) active = null;
    }
  }
  window.addEventListener("pagehide", clear);
  document.addEventListener("visibilitychange", () => {
    if (closed) return;
    if (document.hidden) {
      document.body.hidden = true;
      cancel();
    } else poll();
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
    if (not delim or head.count(digest) != 1 or body.count(original) != 1
            or head.count(console._STYLE) != 1 or head.count(console._hash(console._STYLE)) != 1):
        raise ValueError("unknown_template")
    style = console._STYLE + _SEARCH_STYLE
    head = head.replace(console._STYLE, style).replace(console._hash(console._STYLE), console._hash(style))
    script = "(() => {\n" + console._SCRIPT + _SEARCH + "\n})();\n" + _POLL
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
        return None, ""
    if path == "/events":
        return 0, ""
    if len(path) > 1024 or not path.startswith("/events?"):
        raise ValueError("unknown_route")
    args = {}
    for field in path.removeprefix("/events?").split("&"):
        key, _, raw = field.partition("=")
        if key in args or key not in ("after", "q"):
            raise ValueError("invalid_filter")
        if key == "after":
            if not re.fullmatch("0|[1-9][0-9]{0,2}", raw):
                raise ValueError("invalid_cursor")
            args[key] = int(raw)
        else:
            if not re.fullmatch(r"(?:[a-zA-Z0-9._~+-]|%[0-9a-fA-F]{2})+", raw):
                raise ValueError("invalid_query")
            text = unquote_plus(raw, errors="strict")
            if not (text.isprintable() and text.strip() and len(text) <= 80):
                raise ValueError("invalid_query")
            args[key] = text.strip().lower()
    return args.get("after", 0), args.get("q", "")


def _events(view, after, term=""):
    # Advance past scanned rows, including nonmatches. Never search private state.
    rows = view["events"][:_PAGE_SIZE]
    events = [{k: row[k] for k in _FIELDS if k in row} for row in rows]
    if term:
        names = {a["id"]: a["name"] for a in view["agents"]}
        events = [e for e in events if term in names[e["agent_id"]].lower()
                  or any(term in (e.get(k) or "").lower()
                         for k in ("agent_id", "tool", "kind", "summary", "detail"))]
    result = dict(run_id=view["run_id"], version=view["version"], after=after, next=after + len(rows),
                  events=events, target_effect="unknown")
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()


class ViewServer(dispatch_server.DispatchServer):
    """Use the existing mutual TLS listener and identity policy, with GET-only handlers."""

    def __init__(self, port, runtime, *, tls_dir, identity_policy, reviewer_cert,
                 peer_cert=None, host_step=False, console_proxy=False):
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
        if type(console_proxy) is not bool or (console_proxy and peer_cert is not None):
            raise ValueError("expected_one_console_proxy")
        self.console_proxy = console_proxy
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

    def _snapshot_feed(self, project):
        return native_console._open_feed(self._runtime, project, host_step=self._host_step)

    def snapshot(self, connection, token):
        """Bind the pinned Console backend and actual native user independently."""
        if not self.console_proxy or not re.fullmatch("[a-f0-9]{32}", token):
            raise PermissionError
        scope = self._observer(connection)
        project = scope[0]
        feed, run, _ = self._snapshot_feed(project)
        view = feed.read(run, token)
        if (view["project"], view["tenant"], view["run_id"]) != (project, "synthetic", run):
            raise PermissionError
        keys = {
            "agents": ("id", "parent_id", "depth", "name", "status", "task", "result", "sandbox_deleted"),
            "events": _FIELDS,
            "jobs": ("agent_id", "id", "project", "pipeline", "pipeline_version", "status",
                     "source_commit", "spec_commit", "input_commit", "output_commit",
                     "sha256", "data_processed", "data_total"),
            "artifacts": ("agent_id", "id", "project", "repo", "commit", "path", "digest"),
        }
        result = dict(project=project, run_id=run, version=view["version"], target_effect="unknown")
        for name, fields in keys.items():
            result[name] = [{k: row[k] for k in fields if k in row} for row in view[name]]
        body = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
        if len(body) > 1 << 20 or token.encode() in body or self._observer(connection) != scope:
            raise PermissionError
        return "application/json", body

    def read(self, connection, path):
        if self.console_proxy:
            raise PermissionError
        project, name = self._observer(connection)
        after, term = _route(path)
        feed, run, token = native_console._reader(self._runtime, project, name, host_step=self._host_step)
        if after is None:
            kind, raw = "text/html", _page(feed.console(run, token))
        else:
            kind, raw = "application/json", _events(feed.read(run, token, after=after), after, term)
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
            tokens = self.headers.get_all("authn-token", [])
            if getattr(self.server, "console_proxy", False):
                if self.path != "/snapshot" or len(tokens) != 1 or "Cookie" in self.headers:
                    return self.send_error()
                kind, body = self.server.snapshot(self.connection, tokens[0])
            elif tokens:
                return self.send_error()
            else:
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
    parser.add_argument("--console-proxy", action="store_true",
                        help="Only serve /snapshot to one pinned Console with a live native session")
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
