"""Trusted local operator CLI for a redacted view of one native pilot tree.

The profile name selects a private login on this workstation, never a user
assertion from a browser. No root session or cluster mutation is needed.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile

from . import local_login, native_dispatch, native_pilot, pach_auth
from .native_review import NativeReviewer
from .pach_auth import _require
from .review_feed import ReviewFeed


def _owned(path, kind, mode):
    meta = path.lstat()
    _require(kind(meta.st_mode) and meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == mode
             and (kind is stat.S_ISDIR or meta.st_nlink == 1), "unsafe_console_path")


def _export(directory, version, html):
    dest = directory / f"observer-{version}.html"
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        temp = Path(staging) / "observer"
        with os.fdopen(os.open(temp, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(html.encode())
        try:
            os.link(temp, dest)
        except FileExistsError:
            _owned(dest, stat.S_ISREG, 0o600)
            _require(dest.stat().st_size == temp.stat().st_size and dest.read_bytes() == temp.read_bytes(),
                     "conflicting_export")
    return dest.name


def _workstation(root):
    local_login.PilotCluster(root, "pam-d-0000000000")
    return root / "bin/pachctl"


def _open_feed(root, project, *, host_step):
    """Open a read-only case after checking the local Kubernetes release."""
    return _case_feed(root, project, host_step=host_step, client=_workstation)


def _case_feed(root, project, *, host_step, client):
    """A trusted launcher selects the client. Always check the live cluster and auth."""
    _require(type(host_step) is bool and native_dispatch._TREE.fullmatch(project), "invalid_profile")
    native, case = root / "native", root / project
    for directory in (root, native, case):
        _owned(directory, stat.S_ISDIR, 0o700)
    db = case / "tree.db"
    policy = native / f"{project}-review.json"
    for path in (db, policy):
        _owned(path, stat.S_ISREG, 0o600)
    cli = client(root)
    pin = native_pilot._private(native / "cluster.json")
    local_login._cluster(cli, pin)
    pach_auth._read(cli, "auth", "whoami")  # Anonymous calls must fail on this server.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        (run,), = conn.execute("SELECT run_id FROM runs LIMIT 2").fetchall()
    reviewer = NativeReviewer(cli, pin, policy, host_step=host_step)
    feed = ReviewFeed(db, policy, reviewer, pilot_project=project, host_step=host_step)
    return feed, run, pin["deployment_id"]


def _reader(root, project, name, *, host_step):
    """Open a fresh private observer session for a single trusted host read."""
    _require(name in ("reviewer", "peer"), "invalid_profile")
    feed, run, deployment = _open_feed(root, project, host_step=host_step)
    token = local_login._session(root / "bin/pachctl", deployment,
                                 root / "native" / f"{name}-session.json", name + "@pam.local")
    return feed, run, token


def inspect(root, project, name, *, after=0, export=False, host_step=False):
    feed, run, token = _reader(root, project, name, host_step=host_step)
    view = feed.read(run, token, after=after)
    result = dict(project=project, version=view["version"], events=len(view["events"]),
                  agents=len(view["agents"]), jobs=len(view["jobs"]), files=len(view["artifacts"]))
    if export:
        html = feed.console(run, token, expected_version=view["version"])
        _require(html and token not in html, "unsafe_view")
        result["console"] = _export(root / project, view["version"], html)
    return result


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--name", choices=("reviewer", "peer"), required=True)
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--host-step", action="store_true",
                        help="Inspect a completed two-agent host review with one report")
    args = parser.parse_args(argv)
    try:
        result = inspect(args.runtime.resolve(strict=True), args.project, args.name,
                         after=args.after, export=args.export, host_step=args.host_step)
    except (TypeError, KeyError, ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError):
        raise SystemExit("Review unavailable. Verify the pilot, reader policy, session and version.") from None
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
