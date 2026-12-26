"""Serve one redacted companion simulation to scoped observers over loopback mTLS."""
import json
import os
from pathlib import Path
import ssl
import stat
import sys

from . import console, dispatch_server, native_console, pach_auth, view_service
from .controlled_review import ControlledReview


class ControlledViewServer(dispatch_server.DispatchServer):
    """The operator fixes the root and revision. Browsers supply only a cursor and search term."""

    def __init__(self, port, *, control_db, tenant, project, run_id, revision, tls_dir, identity_policy):
        if (type(port) is not int or not 0 <= port <= 65535
                or not all(p.is_absolute() for p in (control_db, tls_dir, identity_policy))):
            raise ValueError("invalid_view_config")
        native_console._owned(identity_policy, stat.S_ISREG, 0o600)
        self._scope = (tenant, project)
        self._run_id = run_id
        review = ControlledReview(control_db, tenant, project, run_id, revision)
        super().__init__(("127.0.0.1", port), review, identity_policy=identity_policy, tls_dir=tls_dir)
        self.RequestHandlerClass = view_service._Handler
        self.tls.options |= ssl.OP_NO_TICKET
        self.tls.num_tickets = 0

    def _observer(self, connection):
        native_console._owned(self.identity_policy, stat.S_ISREG, 0o600)
        # Dispatch 'inspect' includes managers. Require the exact observer URI as well.
        tenant, project = self._scope
        sans = connection.getpeercert().get("subjectAltName", ())
        if (self.authorize(connection, "inspect") != self._scope
                or [v for k, v in sans if k == "URI"] != [f"spiffe://pam.local/{tenant}/{project}/observer"]):
            raise PermissionError

    def read(self, connection, path):
        self._observer(connection)
        after, term = view_service._route(path)
        view = self.store.read(after=0 if after is None else after)
        state = view["control_state"]
        if (view["mode"] != "simulation" or view["run_id"] != self._run_id
                or (view["tenant"], view["project"]) != self._scope
                or state not in ("active", "completed", "held", "suspended")):
            raise PermissionError
        if after is None:
            # Suspension can change without a new event. Label the state as a snapshot.
            html = console.render(view, observer=True)
            marker = '<section class="observer" aria-label="Observer scope">'
            if marker not in html:
                raise ValueError("unknown_template")
            banner = f'<div class="meta"><b>Control state at page load</b><code>{state}</code></div>'
            kind, raw = "text/html", view_service._page(html.replace(marker, marker + banner, 1))
        else:
            page = json.loads(view_service._events(view, after, term))
            page["control_state"] = state
            kind, raw = "application/json", json.dumps(page, separators=(",", ":"), ensure_ascii=False).encode()
        if not 0 < len(raw) <= 1 << 20:
            raise PermissionError
        self._observer(connection)
        return kind, raw

    def handle_error(self, request, client_address):
        print("Review connection failed.", file=sys.stderr)


def main(argv=None):
    os.umask(0o077)
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    for flag in ("control-db", "tls-dir", "identity-policy"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("tenant", "project", "run-id", "revision"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--port", type=int, default=18449)
    args = parser.parse_args(argv)
    try:
        if args.port == 0:
            raise ValueError
        with ControlledViewServer(**vars(args)) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Review unavailable. Check the listener and private configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
