"""Operator-only tests for the authenticated, dedicated Docker Desktop pilot.

All privileged sessions stay in this process or a fresh owner-only pachctl
configuration. No private data is returned to the reviewer or the harness.
"""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

from . import pach_auth as auth
from .dispatch_demo import PilotCluster
from .dispatch_pach import SCOPE
from .pach_auth import Blocked, _require


def _private(path, *, limit=4096):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(fd)
        _require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                 and not meta.st_mode & 0o077 and meta.st_nlink == 1
                 and 0 < meta.st_size <= limit, "unsafe_operator_file")
        raw = stream.read(limit + 1)
        _require(len(raw) == meta.st_size, "operator_file_changed")
        return auth._object(raw)


def _admin(root):
    """Pin deployment and verify anonymous rejection before reading the root credential."""
    for directory in (root, root / "native"):
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                 and meta.st_mode & 0o777 == 0o700, "unsafe_operator_directory")
    PilotCluster(root, "pam-d-0000000000")  # Check Docker Desktop context, namespace and release.
    pin = _private(root / "native/cluster.json")
    cli = root / "bin/pachctl"
    auth._read(cli, "auth", "whoami")
    info = auth._object(auth._read(cli, "inspect", "cluster", "--raw"))
    _require(pin.get("namespace") == SCOPE and
             all(isinstance(pin.get(k), str) and pin[k] and info.get(k) == pin[k]
                 for k in ("id", "deployment_id"))
             and not info.get("paused") and not info.get("pending_restart"), "cluster_mismatch")
    config = _private(root / "native/admin.json")["v2"]
    context = config["contexts"]["pam"]
    token = context["session_token"]
    _require(config["active_context"] == "pam" and context["pachd_address"] == "grpc://127.0.0.1:30650"
             and re.fullmatch(r"[a-f0-9]{32}", token), "wrong_operator_context")
    _require(auth._read(cli, "auth", "whoami", token=token) == 'You are "pach:root"\n',
             "operator_not_verified")
    for resource in (("cluster",), ("project", "default")):
        bindings = auth._read(cli, "auth", "get", *resource, token=token)
        _require(not any(line.startswith("allClusterUsers:") for line in bindings.splitlines()),
                 "broad_default_grant")
    return cli, pin["deployment_id"], token


def _revoked(cli, token, *, allow_expired=False):
    # An outage, timeout, disabled auth or other failure cannot prove revocation.
    with tempfile.TemporaryDirectory(prefix="pam-revoke-") as home:
        path = Path(home) / "config"
        ctx = dict(pachd_address="grpc://127.0.0.1:30650", session_token=token)
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=ctx))), stream)
        result = subprocess.run([str(cli), "--no-color", "auth", "whoami"], cwd=home, timeout=10,
                                env={"HOME": home, "PACH_CONFIG": str(path)}, capture_output=True,
                                stdin=subprocess.DEVNULL)
    # v2.12.2 returns ErrExpiredToken before expired rows are swept, then
    # ErrBadToken. A natural timeout is insufficient to prove explicit revocation.
    return (result.returncode == 1 and not result.stdout and
            (result.stderr == b"error: provided auth token is corrupted or has expired (try logging in again)\n"
             or (allow_expired and result.stderr == b"error: token expiration is in the past\n")))


@contextmanager
def robot(cli, admin):
    """Only operate on a randomly named test robot, never a caller-selected account."""
    name = "pam-check-" + secrets.token_hex(12)
    principal = "robot:" + name
    with ExitStack() as cleanup:
        cleanup.callback(auth._read, cli, "auth", "revoke", "--user", principal, token=admin)
        token = auth._read(cli, "auth", "get-robot-token", name, "--ttl", "15m", "--quiet",
                           token=admin).strip()
        _require(re.fullmatch(r"[0-9a-f]{32}", token), "unexpected_session")
        identity = auth._read(cli, "auth", "whoami", token=token)
        _require(identity.startswith(f'You are "{principal}"\nsession expires: '), "wrong_session")
        yield principal, token
    _require(_revoked(cli, token), "revocation_unconfirmed")


@contextmanager
def _grant(cli, admin, principal, target):
    def set_role(role):
        auth._read(cli, "auth", "set", "repo", target["repo"], role, principal,
                   "--project", target["project"], token=admin)
    try:
        set_role("repoReader")
        yield
    finally:
        set_role("none")


def _report(root, project, actor):
    from .native_access import _validate
    _require(project in ("pam-live-02", "pam-live-03") and actor in ("a4", "a6"), "unknown_fixture")
    file = "binding-006.json" if actor == "a4" else "binding-011.json"
    row = _private(root / project / file)
    _require(row["actor"] == actor and row["repo"] == "evidence-" + actor
             and row["project"] == project, "wrong_fixture")
    return _validate(dict(project=project, repo=row["repo"], commit=row["commit"],
                          path="/report.md", sha256=row["sha256"]))


def _matrix(root, cli, deployment, admin, own, sibling, foreign):
    from . import native_access as access
    with robot(cli, admin) as (principal, token):
        with _grant(cli, admin, principal, own):
            checks = access.check(root, deployment_id=deployment, principal=principal,
                                  session_token=token, own=own, sibling=sibling, foreign=foreign)
            _require(checks["status"] == "verified", "native_read_matrix_failed")
        # Same still-valid credential, same previously readable commit, role removed.
        _require(access._pfs(cli, token, principal, own, False) == "forbidden"
                 and access._s3(token, principal, own) == "forbidden", "grant_removal_unconfirmed")
        _require(auth._read(cli, "auth", "whoami", token=token).startswith(f'You are "{principal}"\n'),
                 "session_expired_before_revocation")
    return dict(project=own["project"], repo=own["repo"], commit=own["commit"],
                pfs=checks["pfs"], s3=checks["s3"], grant_removed=True, session_revoked=True)


def audit(root):
    cli, deployment, admin = _admin(root)
    first, second = "pam-live-03", "pam-live-02"
    reports = {(p, a): _report(root, p, a) for p in (first, second) for a in ("a4", "a6")}
    rows = []
    for project, other in ((first, second), (second, first)):
        for actor, sibling in (("a4", "a6"), ("a6", "a4")):
            rows.append(_matrix(root, cli, deployment, admin, reports[project, actor],
                                reports[project, sibling], reports[other, actor]))
    return dict(schema=1, native_auth=True, anonymous_rejected=True, checks=rows,
                user_oidc_verified=False, dispatch_authorized=False)


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--audit", action="store_true", required=True,
                        help="Mint and revoke four short-lived readers in this synthetic pilot")
    args = parser.parse_args(argv)
    try:
        result = audit(args.runtime.resolve(strict=True))
    except Blocked as exc:
        print(json.dumps(dict(status="blocked", reason=str(exc))))
        return 1
    except (KeyError, OSError, ValueError, TypeError, RuntimeError, RecursionError, subprocess.SubprocessError):
        print(json.dumps(dict(status="blocked", reason="unverified_operator_check")))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
