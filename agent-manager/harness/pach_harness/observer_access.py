"""Read-only native permission and file checks for the prepared six-agent pilot."""

import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import stat
import subprocess

from . import local_login, native_access, native_console, native_pilot, native_review, native_setup
from . import pach_auth as auth


_PROJECT = "pam-tree-59958b9891"
_REPOS = ("evidence-a1", "evidence-a4", "evidence-a6", "tasks", "review-notes")
_TREE = Path(__file__).resolve().parents[2] / "evidence" / "native-tree.json"
_TREE_SHA256 = "5663dcbb9fec356d12ed88b4047b5bbfe81c26a73a46bff770ca2d5c238291ba"
_FORK_COMMIT = "23ebd2e584d49fcefac989a76971d35ec025db9b"
_FORK_SUFFIX = "-pam." + _FORK_COMMIT[:12]
# v2.12.2 src/server/auth/server/roles.go. PROJECT_CREATE is cluster-scoped.
_MUTATIONS = {
    "project": ["PROJECT_CREATE_REPO", "PROJECT_DELETE", "PROJECT_MODIFY_BINDINGS",
                "PROJECT_SET_DEFAULTS"],
    "repo": ["REPO_WRITE", "REPO_DELETE", "REPO_MODIFY_BINDINGS", "REPO_DELETE_COMMIT",
             "REPO_CREATE_BRANCH", "REPO_DELETE_BRANCH", "REPO_ADD_PIPELINE_READER",
             "REPO_REMOVE_PIPELINE_READER", "REPO_ADD_PIPELINE_WRITER"],
}


def _targets():
    # Never accept command-line file references, paths or projects. This fixed
    # synthetic fixture includes each input commit and the exact copied output.
    raw = _TREE.read_bytes()
    auth._require(hashlib.sha256(raw).hexdigest() == _TREE_SHA256, "tree_pin_mismatch")
    tree = auth._object(raw)
    targets = []
    for artifact in tree["artifacts"]:
        target = {k: artifact[k] for k in ("project", "repo", "commit", "path")}
        target["sha256"] = artifact["digest"]
        targets.append(target)
        if target["repo"] == "review-notes":
            job, = (j for j in tree["jobs"] if j["output_commit"] == target["commit"])
            auth._require(job["sha256"] == target["sha256"], "packet_digest_mismatch")
            targets.append(dict(target, repo="tasks", commit=job["input_commit"]))
    return targets


def _user_cli(cli, name, strict):
    return auth._ObserverCLI(cli, native_review.SCOPES[name][1]) if strict else cli


def _check_current_project(cli, token):
    info = auth._object(auth._read(cli, "inspect", "project", cli.project, "--raw", token=token))
    auth._require(info.get("project") == dict(name=cli.project), "wrong_receipt_project")
    auth._permissions(info, "projectViewer", {"PROJECT_LIST_REPO"})


def _permissions(cli, token, *resource, viewer=False):
    # auth check without a subject requests the caller's own GetPermissions.
    # Match the complete two-line output, rejecting any additional grant.
    raw = auth._read(cli, "auth", "check", *resource, token=token)
    roles = ["projectViewer"] if viewer else []
    permissions = ["PROJECT_LIST_REPO"] if viewer else []
    expected = f"Roles: [{' '.join(roles)}]\nPermissions: [{' '.join(permissions)}]\n"
    auth._require(raw == expected, "unexpected_effective_permissions")
    return dict(roles=roles, permissions=permissions)


def _version(cli, *, require_sanitized_s3):
    # A mismatched client can add version warnings to denial messages. Check
    # both builds and keep the exact stderr checks. version.proto uses strings
    # for the original Go git_tree_modified setting.
    versions = list(native_setup._objects(auth._read(cli, "version", "--raw", "--timeout", "5s")))
    keys = ("major", "minor", "micro")
    suffix = _FORK_SUFFIX if require_sanitized_s3 else ""
    auth._require(len(versions) == 2, "version_mismatch")
    for v in versions:
        auth._require([v.get(k) for k in keys] == [2, 12, 2] and v.get("additional", "") == suffix,
                      "version_mismatch")
        if require_sanitized_s3:
            auth._require(all(type(v[k]) is int for k in keys) and v.get("git_commit") == _FORK_COMMIT
                          and v.get("git_tree_modified") == "false", "version_mismatch")
    return "2.12.2" + suffix


def _hidden(cli, token, *, project=_PROJECT, repo_names=_REPOS, name="peer"):
    # Call only after a positive inspection by the other subject on this project.
    # Require explicit denials for all sampled names and absence from both catalogs.
    def denied(*args):
        try:
            auth._read(cli, "inspect", *args, "--raw", token=token)
        except auth.MetadataDenied:
            return
        raise auth.Blocked("foreign_metadata_visible")

    denied("project", project)
    for repo in repo_names:
        denied("repo", repo, "--project", project)
    own = native_review.SCOPES[name][1]
    projects = [item["project"]["name"] for item in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=token))]
    repos = [item["repo"] for item in native_setup._objects(
        auth._read(cli, "list", "repo", "--all-projects", "--raw", token=token))]
    auth._require(own in projects and project not in projects
                  and all(isinstance(p, str) and p for p in projects)
                  and len(set(projects)) == len(projects), "project_inventory_mismatch")
    auth._require(dict(project=dict(name=own), name="review-notes", type="user") in repos
                  and all(isinstance(r["project"]["name"], str)
                          and r["project"]["name"] and r["project"]["name"] != project for r in repos),
                  "repo_inventory_mismatch")
    auth._require(not auth._read(cli, "list", "repo", "--project", project, "--raw",
                               token=token).strip(), "foreign_metadata_visible")


def _sample(root, cli, pin, name, targets, *, require_hidden=False, require_sanitized_s3=False):
    email = name + "@pam.local"
    user = "user:" + email
    profile = root / "native" / f"{name}-session.json"
    cli = _user_cli(cli, name, require_sanitized_s3)
    token = local_login._session(cli, pin["deployment_id"], profile, email)
    if require_sanitized_s3:
        _check_current_project(cli, token)

    viewer = name == "reviewer"
    if require_hidden and not viewer:
        _hidden(cli, token)
    else:
        native_review._grants(cli, token, _PROJECT, own=viewer)
    project = _permissions(cli, token, "project", _PROJECT, viewer=viewer)
    repos = {repo: _permissions(cli, token, "repo", repo, "--project", _PROJECT) for repo in _REPOS}

    # Confirm both transports work with this exact session in its own separate
    # receipt project. A missing object or generic error can never count as denial.
    own = native_review.SCOPES[name][1]
    control = native_review._receipt(root, own)
    native_review._check_receipt(cli, token, user, control, True)
    controls = dict(project=own, pfs="verified", s3="verified")
    expected_s3 = "access_denied_403" if require_sanitized_s3 else "forbidden"
    reads = []
    for target in targets:
        pfs = native_access._pfs(cli, token, user, target, False)
        s3 = native_access._s3(token, user, target, require_sanitized=require_sanitized_s3)
        auth._require(pfs == "forbidden" and s3 == expected_s3, "tree_file_denial_unconfirmed")
        reads.append(dict(repo=target["repo"], commit=target["commit"], path=target["path"],
                          pfs=pfs, s3=s3))
    if require_sanitized_s3:
        # A 403 carries no principal. Bracket this user's reads with the same
        # pinned receipt, anonymous rejection and signed, digest-checked reads.
        native_review._check_receipt(cli, token, user, control, True)
        controls["signed_s3_before_after"] = True
    local_login._cluster(cli, pin)
    auth._require(local_login._session(cli, pin["deployment_id"], profile, email) == token,
                  "session_changed")
    return dict(profile=name, project=project, repos=repos, tree_reads=reads, control=controls)


def check(root, *, require_hidden=False, require_sanitized_s3=False):
    """Check two existing user sessions. Never request a grant or use an admin session."""
    auth._require(type(require_hidden) is bool and type(require_sanitized_s3) is bool
                  and (not require_sanitized_s3 or require_hidden), "invalid_check_mode")
    native = root / "native"
    for directory in (root, native):
        native_console._owned(directory, stat.S_ISDIR, 0o700)
    targets = _targets()
    cli = root / "bin/pachctl"
    local_login.PilotCluster(root, "pam-d-0000000000")
    pin = native_pilot._private(native / "cluster.json")
    local_login._cluster(cli, pin)
    auth._read(cli, "auth", "whoami")  # Require explicit anonymous rejection.
    version = _version(cli, require_sanitized_s3=require_sanitized_s3)

    rows = [_sample(root, cli, pin, name, targets, require_hidden=require_hidden,
                    require_sanitized_s3=require_sanitized_s3)
            for name in ("reviewer", "peer")]
    report = dict(schema=2 if require_hidden else 1, status="verified", project=_PROJECT,
                  version=version, checks=rows,
                  foreign_metadata_visible=not require_hidden, mutation_permissions_absent=_MUTATIONS,
                  permission_source=("GetPermissions, viewer inspection and peer metadata denials"
                                     if require_hidden else "GetPermissions and inspect auth_info"),
                  write_probes_performed=False, cluster_permissions_checked=False,
                  tree_object_existence_rechecked=False, dispatch_authorized=False)
    if require_sanitized_s3:
        report.update(schema=3, sanitized_s3_required=True, server_git_commit=_FORK_COMMIT)
    return report


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--require-hidden-metadata", action="store_true")
    parser.add_argument("--require-sanitized-s3", action="store_true",
                        help="Require restricted fork S3 denials with --require-hidden-metadata")
    args = parser.parse_args(argv)
    try:
        report = check(args.runtime.resolve(strict=True), require_hidden=args.require_hidden_metadata,
                       require_sanitized_s3=args.require_sanitized_s3)
    except auth.Blocked as exc:
        report = {"status": "blocked", "reason": str(exc)}
    except (OSError, RuntimeError, KeyError, ValueError, TypeError, HTTPException, subprocess.SubprocessError):
        report = {"status": "blocked", "reason": "unverified_input_or_response"}
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
