"""Run the loopback Console against two prepared, read-only host review cases."""
from contextlib import contextmanager
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import ssl
import tempfile
from threading import Thread

from . import dispatch_demo, native_pilot, pach_auth, view_service
from .issuer_probe import CASES
from .pach_auth import _require


def _get(directory, port, name, path, *, forbidden=False, method="GET"):
    client = directory / name
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=client / "ca.crt")
    context.load_cert_chain(client / "tls.crt", client / "tls.key")
    conn = HTTPSConnection("127.0.0.1", port, context=context, timeout=30)
    try:
        conn.request(method, path)
        with conn.getresponse() as response:
            data = response.read((1 << 20) + 1)
            _require(response.getheader("Cache-Control") == "private, no-store"
                     and 0 < len(data) <= 1 << 20, "unsafe_response")
            if forbidden:
                _require(response.status == 403 and data == view_service._DENIED, "expected_denial")
                return
            _require(response.status == 200, "missing_view")
            return data
    finally:
        conn.close()


@contextmanager
def _listener(root, assignments):
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        clients = {name: ("synthetic", project, "observer") for name, project in assignments.items()}
        clients["unlisted"] = clients["reviewer"]
        pins = dispatch_demo.certificates(directory, assignments["reviewer"], principals=clients)
        policy = directory / "policy.json"
        entries = [dict(role="observer", tenant="synthetic", project=project, sha256=pins[name])
                   for name, project in assignments.items()]

        def update(allowed):
            staged = directory / "pending"
            with os.fdopen(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                json.dump(dict(schema=1, principals=allowed), f)
            os.replace(staged, policy)

        update(entries)
        with view_service.ViewServer(0, root, tls_dir=directory / "service", identity_policy=policy,
                                     reviewer_cert=directory / "reviewer/tls.crt",
                                     peer_cert=directory / "peer/tls.crt", host_step=True) as server:
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                def request(name, *args, **kwargs):
                    return _get(directory, server.server_port, name, *args, **kwargs)

                yield request, lambda: update(entries[1:])
            finally:
                server.shutdown()
                thread.join(timeout=3)


def probe(root):
    results = []
    with _listener(root, CASES) as (request, revoke):
        for name, project in CASES.items():
            other, = [p for p in CASES.values() if p != project]
            record = native_pilot._private(root / project / "host.json")
            page = request(name, "/")
            _require(record["run_id"].encode() in page and other.encode() not in page
                     and b"Host-selected proposals" in page and b"event-search" in page, "wrong_page")
            change = pach_auth._object(request(name, "/events?after=4"))
            _require(change["run_id"] == record["run_id"] and change["version"] == change["next"] == 8
                     and [e["seq"] for e in change["events"]] == [5, 6, 7, 8]
                     and change["target_effect"] == "unknown", "cursor_mismatch")
            search = pach_auth._object(request(name, "/events?after=0&q=Capacity"))
            _require(search["run_id"] == record["run_id"] and search["next"] == 8
                     and any(e["agent_id"] == "a2" for e in search["events"]), "wrong_search")
            request(name, "/events?project=" + other, forbidden=True)
            request(name, "/events?name=peer", forbidden=True)
            request(name, "/events", method="POST", forbidden=True)
            results.append(dict(project=project, events=8, after_four=4,
                                capacity_hits=[e["seq"] for e in search["events"]]))
        request("unlisted", "/", forbidden=True)
        revoke()
        request("reviewer", "/events?after=8", forbidden=True)
        request("reviewer", "/events?q=Capacity", forbidden=True)
        _require(pach_auth._object(request("peer", "/events?after=8"))["events"] == [], "peer_unavailable")

    # Trust a new peer certificate assigned to HOLD. The server must still reject
    # it because the peer's actual native user has no access to the HOLD review.
    with _listener(root, dict(reviewer=CASES["reviewer"], peer=CASES["reviewer"])) as (request, _):
        request("peer", "/", forbidden=True)
        request("peer", "/events?after=8", forbidden=True)
        request("reviewer", "/")
    return dict(schema=1, status="verified", transport="loopback mTLS", observations=results,
                denied=["unknown_certificate", "foreign_native_profile", "assigned_project_override",
                        "profile_override", "post", "revoked_cursor", "revoked_search"],
                no_store=True, target_effect="unknown")


def main(argv=None):
    os.umask(0o077)
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = probe(args.runtime.resolve(strict=True))
    except Exception:
        print('{"status":"unverified"}')
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
