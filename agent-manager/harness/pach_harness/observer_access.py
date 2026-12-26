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


def _permissions(cli, token, *resource, viewer=False):
    # auth check without a subject requests the caller's own GetPermissions.
    # Match the complete two-line output, rejecting any additional grant.
    raw = auth._read(cli, "auth", "check", *resource, token=token)
    roles = ["projectViewer"] if viewer else []
    permissions = ["PROJECT_LIST_REPO"] if viewer else []
    expected = f"Roles: [{' '.join(roles)}]\nPermissions: [{' '.join(permissions)}]\n"
    auth._require(raw == expected, "unexpected_effective_permissions")
    return dict(roles=roles, permissions=permissions)


def _hidden(cli, token):
    # Call only after a positive inspection by the other subject on this project.
    # Require explicit denials for all six names and absence from both catalogs.
    def denied(*args):
        try:
            auth._read(cli, "inspect", *args, "--raw", token=token)
        except auth.MetadataDenied:
            return
        raise auth.Blocked("foreign_metadata_visible")

    denied("project", _PROJECT)
    for repo in _REPOS:
        denied("repo", repo, "--project", _PROJECT)
    own = native_review.SCOPES["peer"][1]
    projects = [item["project"]["name"] for item in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=token))]
    repos = [item["repo"] for item in native_setup._objects(
        auth._read(cli, "list", "repo", "--all-projects", "--raw", token=token))]
    auth._require(own in projects and _PROJECT not in projects
                  and all(isinstance(p, str) and p for p in projects)
                  and len(set(projects)) == len(projects), "project_inventory_mismatch")
    auth._require(dict(project=dict(name=own), name="review-notes", type="user") in repos
                  and all(isinstance(r["project"]["name"], str)
                          and r["project"]["name"] and r["project"]["name"] != _PROJECT for r in repos),
                  "repo_inventory_mismatch")
    auth._require(not auth._read(cli, "list", "repo", "--project", _PROJECT, "--raw",
                               token=token).strip(), "foreign_metadata_visible")


def _sample(root, cli, pin, name, targets, *, require_hidden=False):
    email = name + "@pam.local"
    user = "user:" + email
    profile = root / "native" / f"{name}-session.json"
    token = local_login._session(cli, pin["deployment_id"], profile, email)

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
    reads = []
    for target in targets:
        pfs = native_access._pfs(cli, token, user, target, False)
        s3 = native_access._s3(token, user, target)
        auth._require(pfs == "forbidden" and s3 == "forbidden", "tree_file_denial_unconfirmed")
        reads.append(dict(repo=target["repo"], commit=target["commit"], path=target["path"],
                          pfs=pfs, s3=s3))
    local_login._cluster(cli, pin)
    auth._require(local_login._session(cli, pin["deployment_id"], profile, email) == token,
                  "session_changed")
    return dict(profile=name, project=project, repos=repos, tree_reads=reads,
                control=dict(project=own, pfs="verified", s3="verified"))


def check(root, *, require_hidden=False):
    """Check two existing user sessions. Never request a grant or use an admin session."""
    native = root / "native"
    for directory in (root, native):
        native_console._owned(directory, stat.S_ISDIR, 0o700)
    targets = _targets()
    cli = root / "bin/pachctl"
    local_login.PilotCluster(root, "pam-d-0000000000")
    pin = native_pilot._private(native / "cluster.json")
    local_login._cluster(cli, pin)
    auth._read(cli, "auth", "whoami")  # Require explicit anonymous rejection.
    versions = list(native_setup._objects(auth._read(cli, "version", "--raw", "--timeout", "5s")))
    auth._require(len(versions) == 2 and all(
        v.get("additional", "") == "" and [v.get(k) for k in ("major", "minor", "micro")] == [2, 12, 2]
        for v in versions), "version_mismatch")

    rows = [_sample(root, cli, pin, name, targets, require_hidden=require_hidden)
            for name in ("reviewer", "peer")]
    return dict(schema=2 if require_hidden else 1, status="verified", project=_PROJECT,
                version="2.12.2", checks=rows,
                foreign_metadata_visible=not require_hidden, mutation_permissions_absent=_MUTATIONS,
                permission_source=("GetPermissions, viewer inspection and peer metadata denials"
                                   if require_hidden else "GetPermissions and inspect auth_info"),
                write_probes_performed=False, cluster_permissions_checked=False,
                tree_object_existence_rechecked=False, dispatch_authorized=False)


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--require-hidden-metadata", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = check(args.runtime.resolve(strict=True), require_hidden=args.require_hidden_metadata)
    except auth.Blocked as exc:
        report = {"status": "blocked", "reason": str(exc)}
    except (OSError, RuntimeError, KeyError, ValueError, TypeError, HTTPException, subprocess.SubprocessError):
        report = {"status": "blocked", "reason": "unverified_input_or_response"}
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
