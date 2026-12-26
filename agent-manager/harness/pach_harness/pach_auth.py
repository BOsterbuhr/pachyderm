"""Read-only native permission check on the dedicated Pachyderm 2.12.2 port forward.

Without --profile, check anonymous rejection and always exit blocked. For a scoped
check, use an operator-owned private JSON file outside Git with project, other_project,
deployment_id, principal (user email with user: prefix), session_token, idp_id and
idp_token. The separate audit session needs CLUSTER_IDENTITY_LIST_IDPS. Neither
session should be supplied to a model, worker or command line.

Success covers the sampled projectViewer and repoReader bindings only. It does
not verify the upstream issuer, audience, session origin, cluster-wide privileges,
revocation, direct PFS or S3 denials, or authenticate this plaintext port forward.
"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


_PROJECT = re.compile(r"pam-d-[a-f0-9]{10}")
_FIELDS = {"project", "other_project", "deployment_id", "principal",
           "session_token", "idp_id", "idp_token"}
# v2.12.2 src/server/auth/server/roles.go. repoReader also grants pipeline
# reader administration, so this check cannot certify a mutation-free observer.
_READER = {"REPO_READ", "REPO_INSPECT_COMMIT", "REPO_LIST_COMMIT", "REPO_LIST_BRANCH",
           "REPO_LIST_FILE", "REPO_INSPECT_FILE", "REPO_ADD_PIPELINE_READER",
           "REPO_REMOVE_PIPELINE_READER", "PIPELINE_LIST_JOB"}


class Blocked(RuntimeError):
    """A fixed reason code safe for the operator report."""


class MetadataDenied(Blocked):
    """Exact public inspection denial emitted by the metadata-restricted fork."""


@dataclass(frozen=True)
class _ObserverCLI:
    """An executable and the observer's own receipt project, without credentials."""

    path: Path
    project: str


def _configure_cli(cli, context):
    # InspectCluster checks the current project before the requested command.
    # Leave anonymous calls and ordinary CLI paths on their original defaults.
    if isinstance(cli, _ObserverCLI):
        if context.get("session_token"):
            _require(_PROJECT.fullmatch(cli.project), "invalid_receipt_project")
            context["project"] = cli.project
        return cli.path
    return cli


def _require(condition, reason):
    if not condition:
        raise Blocked(reason)


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate_field")
    return result


def _object(raw):
    result = json.loads(raw, object_pairs_hook=_unique)
    _require(isinstance(result, dict), "expected_object")
    return result


def _profile(path, project):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and not info.st_mode & 0o077 and info.st_nlink == 1
                 and 0 < info.st_size <= 4096, "unsafe_profile")
        raw = stream.read(4097)
        _require(len(raw) == info.st_size, "unsafe_profile")
    p = _object(raw)
    _require(p.keys() == _FIELDS and all(isinstance(v, str) for v in p.values()),
             "invalid_profile")
    _require(p["project"] == project and _PROJECT.fullmatch(p["other_project"])
             and p["other_project"] != project, "project_mismatch")
    _require(re.fullmatch(r"user:[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+", p["principal"])
             and p["principal"].lower() != "user:kilgore@kilgore.trout"
             and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", p["idp_id"])
             and re.fullmatch(r"[A-Za-z0-9]{32}", p["deployment_id"])
             and all(re.fullmatch(r"[a-f0-9]{32}", p[k]) for k in ("session_token", "idp_token"))
             and p["session_token"] != p["idp_token"], "invalid_profile")
    return p


def _read(cli, *args, token=None):
    # Each call gets only its own credential, including the enterprise context
    # used by idp list-connector. Do not inherit DEX_TOKEN, KUBECONFIG or proxies.
    context = {"pachd_address": "grpc://127.0.0.1:30650"}
    if token is not None:
        context["session_token"] = token
    cli = _configure_cli(cli, context)
    config = {"v2": {"active_context": "pam", "active_enterprise_context": "pam",
                     "metrics": False, "contexts": {"pam": context}}}
    with tempfile.TemporaryDirectory(prefix="pam-auth-") as home:
        path = Path(home) / "config"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(config, stream)
        result = subprocess.run([str(cli), "--no-color", *args], cwd=home,
                                env={"HOME": home, "PACH_CONFIG": str(path)},
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    if args == ("auth", "whoami") and token is None:
        if result.returncode == 1 and not result.stdout:
            if result.stderr == b"error: the auth service is not activated\n":
                raise Blocked("auth_inactive")
            if result.stderr in (b"error: no authentication token (try logging in)\n",
                                 b"error: no authentication metadata (try logging in)\n"):
                return
        raise Blocked("anonymous_check_failed")
    # Only authenticated inspect calls can supply an explicit metadata denial.
    # Unknown names, transport failures and inaccessible file contents are distinct.
    if (token and result.returncode == 1 and not result.stdout and len(args) >= 4
            and args[0] == "inspect" and args[1] in ("project", "repo") and args[-1] == "--raw"):
        detail = args[1].encode() + b" metadata access denied\n"
        rpc = b"rpc error: code = PermissionDenied desc = " + detail
        # The fork's inspect project scrubs the gRPC status. Inspect repo
        # preserves it. RunFixedArgs prints either message without a prefix.
        bare = detail if args[1] == "project" else rpc
        if result.stderr in (bare, b"error: " + detail, b"error: " + rpc):
            raise MetadataDenied("metadata_denied")
    _require(result.returncode == 0, "pachctl_failed")
    return result.stdout.decode()


def _permissions(info, role, expected):
    # InspectProjectV2/InspectRepo populate auth_info even with zero grants.
    # Missing auth_info, a missing resource and command failures never count as denial.
    grants = info.get("auth_info")
    _require(isinstance(grants, dict) and grants.keys() <= {"roles", "permissions"},
             "missing_auth_info")
    permissions = grants.get("permissions", [])
    _require(grants.get("roles", []) == ([role] if role else [])
             and isinstance(permissions, list) and len(permissions) == len(expected)
             and all(isinstance(item, str) for item in permissions)
             and set(permissions) == expected, "scope_mismatch")


def check(runtime, project, profile=None):
    """Verify only native per-resource grants. Never grant dispatch authority."""
    _require(_PROJECT.fullmatch(project), "invalid_project")
    cli = Path(runtime).resolve(strict=True) / "bin/pachctl"
    _require(cli.is_file() and os.access(cli, os.X_OK), "pachctl_missing")
    raw = _read(cli, "version", "--raw", "--timeout", "5s").strip()
    client, end = json.JSONDecoder(object_pairs_hook=_unique).raw_decode(raw)
    for version in (client, _object(raw[end:])):
        _require(isinstance(version, dict) and version.get("additional", "") == ""
                 and [version.get(k) for k in ("major", "minor", "micro")] == [2, 12, 2],
                 "version_mismatch")
    _read(cli, "auth", "whoami")
    _require(profile is not None, "profile_required")
    p = _profile(profile, project)
    cluster = _object(_read(cli, "inspect", "cluster", "--raw"))
    _require(cluster.get("deployment_id") == p["deployment_id"]
             and cluster.get("paused", False) is False
             and cluster.get("pending_restart", False) is False, "cluster_mismatch")

    token = p["session_token"]
    identity = _read(cli, "auth", "whoami", token=token)
    match = re.fullmatch(r'You are "([^"\n]+)"\nsession expires: (.+)\n', identity)
    _require(match and match[1] == p["principal"], "principal_mismatch")
    expires = datetime.strptime(match[2], "%d %b %y %H:%M UTC").replace(tzinfo=timezone.utc)
    _require(expires > datetime.now(timezone.utc), "session_expired")
    for name in (project, p["other_project"]):
        own = name == project
        ref = {"name": name}
        info = _object(_read(cli, "inspect", "project", name, "--raw", token=token))
        _require(info.get("project") == ref, "project_mismatch")
        _permissions(info, "projectViewer" if own else None, {"PROJECT_LIST_REPO"} if own else set())
        for repo in ("tasks", "review-notes"):
            info = _object(_read(cli, "inspect", "repo", repo, "--project", name,
                                 "--raw", token=token))
            _require(info.get("repo") == {"project": ref, "name": repo, "type": "user"},
                     "repo_mismatch")
            _permissions(info, "repoReader" if own else None, _READER if own else set())

    # Use the audit session only after the complete caller check. Pin one OIDC
    # connector. Empty, mock, extra and inaccessible inventories block.
    connectors = _read(cli, "idp", "list-connector", token=p["idp_token"])
    _require(re.fullmatch(re.escape(p["idp_id"]) + r" - [\w .-]+ \(oidc\)\n", connectors),
             "connector_mismatch")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostic can expose credentials typed by mistake.
        super().error("Invalid preflight arguments. See --help.")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--profile", type=Path, help="Private JSON file with pinned identity and scopes")
    args = parser.parse_args(argv)
    try:
        check(args.runtime, args.project, args.profile)
    except Blocked as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}))
        return 1
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        print(json.dumps({"status": "blocked", "reason": "unverified_input_or_response"}))
        return 1
    print(json.dumps({"status": "native_scope_verified", "dispatch_authorized": False,
                      "unverified": ["issuer", "audience", "revocation", "direct_pfs", "s3"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
