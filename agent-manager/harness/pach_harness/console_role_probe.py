"""Test a temporary projectViewer withdrawal against the installed synthetic Console."""
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal

from . import native_pilot, native_review, observer_access, observer_mutation, pach_auth as auth
from .pach_auth import _require

_PROJECT = observer_access._PROJECT
_VIEWER = observer_mutation._VIEWER
_OWNER = ("pach:root: [projectOwner]",)
_GRANTED = _OWNER + (f"{_VIEWER}: [projectViewer]",)


def _snapshot(token, *, denied=False):
    headers = {"Host": "localhost:4000"}
    if token is not None:
        headers["authn-token"] = token
    conn = HTTPConnection("127.0.0.1", 4000, timeout=14)
    try:
        conn.request("GET", "/agent-manager/v1/reviews/" + _PROJECT, headers=headers)
        with conn.getresponse() as response:
            raw = response.read(1048577)
            _require(response.getheader("Cache-Control") == "private, no-store", "unexpected_cache_policy")
            if denied:
                _require(response.status == 403 and not raw, "denial_unconfirmed")
                return None
            _require(response.status == 200 and 0 < len(raw) <= 1048576
                     and response.headers.get_content_type() == "application/json", "review_unavailable")
    finally:
        conn.close()
    obj = auth._object(raw)
    _require(obj.get("project") == _PROJECT and obj.get("target_effect") == "unknown"
             and obj.get("version") == 26 and [e["seq"] for e in obj["events"]] == list(range(1, 27))
             and len(obj["agents"]) == 6 and len(obj["jobs"]) == 3 and len(obj["artifacts"]) == 6
             and all("content" not in item for item in obj["artifacts"])
             and token.encode() not in raw, "unexpected_review")
    return sha256(raw).digest()


def _bindings(cli, admin):
    return tuple(sorted(auth._read(cli, "auth", "get", "project", _PROJECT, token=admin).splitlines()))


def _effective(cli, token, *, granted):
    observer_access._permissions(cli, token, "project", _PROJECT, viewer=granted)


def _withdraw(cli, admin, reviewer):
    def change(role):
        auth._read(cli, "auth", "set", "project", _PROJECT, role, _VIEWER, token=admin)

    # Never grant a missing role as part of setup or overwrite a different binding.
    _require(_bindings(cli, admin) == _GRANTED, "unexpected_baseline")
    _effective(cli, reviewer, granted=True)
    try:
        change("none")
        _require(_bindings(cli, admin) == _OWNER, "removal_unconfirmed")
        _effective(cli, reviewer, granted=False)
        _snapshot(reviewer, denied=True)
        _require(auth._read(cli, "auth", "whoami", token=reviewer).startswith(f'You are "{_VIEWER}"\n'),
                 "client_session_invalid")
        _snapshot(reviewer, denied=True)
        _effective(cli, reviewer, granted=False)
    finally:
        try:
            current = _bindings(cli, admin)
            if current == _OWNER:
                change("projectViewer")
            _require(_bindings(cli, admin) == _GRANTED, "restore_unconfirmed")
            _effective(cli, reviewer, granted=True)
        except Exception:
            raise auth.Blocked("restore_unconfirmed") from None


def _peer(cli, token, *, require_hidden):
    _effective(cli, token, granted=False)
    if require_hidden:
        observer_access._hidden(cli, token)
        for name in observer_access._REPOS:
            observer_access._permissions(cli, token, "repo", name, "--project", _PROJECT)
    else:
        native_review._grants(cli, token, _PROJECT, own=False)


def run(root, *, withdraw=False, require_hidden=False):
    _require(type(require_hidden) is bool and type(withdraw) is bool, "invalid_check_mode")
    cli, deployment, admin = native_pilot._admin(root)
    _require(_bindings(cli, admin) == _GRANTED, "unexpected_baseline")
    observer_access._targets()
    sessions = observer_mutation._sessions(root, cli, deployment)
    reviewer = sessions["reviewer"]
    _effective(cli, reviewer, granted=True)
    native_review._grants(cli, reviewer, _PROJECT, own=True)
    _peer(cli, sessions["peer"], require_hidden=require_hidden)
    _snapshot(None, denied=True)
    _snapshot(sessions["peer"], denied=True)
    before = _snapshot(reviewer)
    if withdraw:
        _withdraw(cli, admin, reviewer)
    _require(observer_mutation._sessions(root, cli, deployment) == sessions, "session_changed")
    native_review._grants(cli, reviewer, _PROJECT, own=True)
    _effective(cli, reviewer, granted=True)
    _peer(cli, sessions["peer"], require_hidden=require_hidden)
    _require(_snapshot(reviewer) == before, "snapshot_changed")
    _snapshot(sessions["peer"], denied=True)
    return dict(status="verified", schema=2, project=_PROJECT, anonymous_denied=True,
                foreign_inspection_denied=require_hidden,
                effective_permissions_checked=True, denied_requests_during_withdrawal=2 if withdraw else 0,
                peer_denied_before_and_after=True, unchanged_review=True, same_session=True,
                viewer_role_withdrawn_and_restored=withdraw, denial_during_withdrawal=403 if withdraw else None,
                agents=6, events=26, jobs=3, file_references=6, target_effect="unknown")


def _interrupt(*_):
    raise KeyboardInterrupt


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--require-hidden-metadata", action="store_true")
    parser.add_argument("action", choices=("check", "withdraw-and-restore"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        result = run(args.runtime.resolve(strict=True), withdraw=args.action == "withdraw-and-restore",
                     require_hidden=args.require_hidden_metadata)
    except auth.Blocked as exc:
        result = dict(status="blocked", reason=str(exc))
    except (Exception, KeyboardInterrupt):
        result = dict(status="blocked", reason="review_or_restore_unverified")
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
