"""Opt-in, synthetic projectViewer write probes on a fresh local pilot project."""

from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from . import local_login, native_access, native_dispatch, native_pilot, native_review
from . import native_setup, observer_access
from . import pach_auth as auth
from .dispatch_demo import save
from .pach_auth import _require


_VIEWER = "user:reviewer@pam.local"
_PFS = b"pilot pfs sentinel\n"
_S3 = b"pilot s3 sentinel\n"
_CANARY = b"synthetic canary\n"


def _sessions(root, cli, deployment, *, strict=False):
    sessions = {}
    for name in ("reviewer", "peer"):
        user_cli = observer_access._user_cli(cli, name, strict)
        profile = root / "native" / f"{name}-session.json"
        sessions[name] = local_login._session(user_cli, deployment, profile, name + "@pam.local")
        if strict:
            observer_access._check_current_project(user_cli, sessions[name])
    return sessions


def _repo(project):
    return dict(project=dict(name=project), name="data", type="user")


def _grants(cli, admin, project, sessions, *, viewer=False, require_hidden=False):
    flags = ("--project", project)
    expected = ["pach:root: [projectOwner]"]
    if viewer:
        expected.append(_VIEWER + ": [projectViewer]")
    bindings = auth._read(cli, "auth", "get", "project", project, token=admin)
    repo = auth._read(cli, "auth", "get", "repo", "data", *flags, token=admin)
    _require(sorted(bindings.splitlines()) == sorted(expected)
             and repo.splitlines() == ["pach:root: [repoOwner]"], "unexpected_bindings")
    if require_hidden and not viewer:
        # Confirm the names independently before treating hidden lookups as denials.
        info = auth._object(auth._read(cli, "inspect", "project", project, "--raw", token=admin))
        _require(info.get("project") == dict(name=project), "wrong_project")
        info = auth._object(auth._read(cli, "inspect", "repo", "data", *flags, "--raw", token=admin))
        _require(info.get("repo") == _repo(project), "wrong_repo")
    for name, token in sessions.items():
        own = viewer and name == "reviewer"
        user_cli = observer_access._user_cli(cli, name, require_hidden)
        observer_access._permissions(user_cli, token, "project", project, viewer=own)
        observer_access._permissions(user_cli, token, "repo", "data", *flags)
        if require_hidden and not own:
            observer_access._hidden(user_cli, token, project=project, repo_names=("data",), name=name)
            continue
        info = auth._object(auth._read(user_cli, "inspect", "project", project, "--raw", token=token))
        _require(info.get("project") == dict(name=project), "wrong_project")
        auth._permissions(info, "projectViewer" if own else None, {"PROJECT_LIST_REPO"} if own else set())
        info = auth._object(auth._read(user_cli, "inspect", "repo", "data", *flags, "--raw", token=token))
        _require(info.get("repo") == _repo(project), "wrong_repo")
        auth._permissions(info, None, set())


def _head(cli, admin, project, sentinel):
    def read(*args):
        return auth._read(cli, *args, "--project", project, token=admin)

    repo = auth._object(read("list", "repo", "--raw"))
    _require(repo.get("repo") == _repo(project), "changed_inventory")
    info = auth._object(read("wait", "commit", "data@master", "--raw"))
    commit = info["commit"]
    cid = commit["id"]
    _require(commit["repo"] == _repo(project) and re.fullmatch("[0-9a-f]{12}4[0-9a-f]{19}", cid)
             and info.get("finished") and not info.get("error"), "invalid_head")
    # Parsing a single JSON object rejects any extra files, including the canary.
    item = auth._object(read("list", "file", f"data@{cid}:/", "--raw"))
    file = item["file"]
    _require(file["commit"]["repo"] == _repo(project) and file["commit"]["id"] == cid
             and file["path"] == "/sentinel.txt" and item["file_type"] == "FILE"
             and item["size_bytes"] == str(len(sentinel))
             and read("get", "file", f"data@{cid}:/sentinel.txt").encode() == sentinel,
             "changed_sentinel")
    return dict(project=project, repo="data", commit=cid, path="/sentinel.txt",
                sha256=hashlib.sha256(sentinel).hexdigest())


def _write(cli, deployment, token, project, *args, body=b""):
    with tempfile.TemporaryDirectory(prefix="pam-canary-") as home:
        path = Path(home) / "config"
        config = local_login._config(deployment, token)
        cli = auth._configure_cli(cli, config["v2"]["contexts"]["pam"])
        local_login._write(path, config)
        return subprocess.run([str(cli), "--no-color", *args, "--project", project], cwd=home,
                              env={"HOME": home, "PACH_CONFIG": str(path)}, input=body,
                              capture_output=True, timeout=10)


def _helper(root):
    directory = root / "bin"
    path = directory / "pam-observer-put"
    parent = directory.lstat()
    _require(root.is_absolute() and not root.is_symlink() and stat.S_ISDIR(parent.st_mode)
             and parent.st_uid == os.getuid() and not parent.st_mode & 0o022, "unsafe_put_helper")
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and stat.S_IMODE(info.st_mode) in (0o500, 0o700) and os.access(path, os.X_OK),
             "unsafe_put_helper")
    return path


def _native_put(root, deployment, token, project, name):
    # A hidden peer's pachctl put file stops at InspectRepo before ModifyFile.
    # The helper performs just the fixed native write and checks its exact outcome.
    _require(name in ("writer", "reviewer", "peer") and native_dispatch._TREE.fullmatch(project),
             "invalid_put_scope")
    helper = _helper(root)
    with tempfile.TemporaryDirectory(prefix="pam-canary-") as home:
        path = Path(home) / "config"
        local_login._write(path, local_login._config(deployment, token))
        result = subprocess.run([str(helper), project, name], cwd=home, stdin=subprocess.DEVNULL,
                                env={"HOME": home, "PACH_CONFIG": str(path)},
                                capture_output=True, timeout=10)
    expected = b"written\n" if name == "writer" else b"repo_write_denied\n"
    _require(result.returncode == 0 and result.stderr == b"" and result.stdout == expected,
             "pfs_control_failed" if name == "writer" else "pfs_denial_unconfirmed")


def _put(project, token, *, control=False):
    # SigV4 for the two fixed branch paths. Never send the operator token over HTTP.
    name, body = ("sentinel", _S3) if control else ("canary", _CANARY)
    uri = f"/master.data.{project}/{name}.txt"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/us-east-1/s3/aws4_request"
    digest = hashlib.sha256(body).hexdigest()
    headers = {"host": native_access._S3_HOST, "x-amz-content-sha256": digest, "x-amz-date": stamp}
    signed = ";".join(headers)
    canonical = "".join(f"{key}:{value}\n" for key, value in headers.items())
    request = f"PUT\n{uri}\n\n{canonical}\n{signed}\n{digest}"
    message = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
    key = ("AWS4" + token).encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, message.encode(), "sha256").hex()
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={token}/{scope}, "
                                f"SignedHeaders={signed}, Signature={signature}")
    conn = HTTPConnection("127.0.0.1", 30600, timeout=10)
    try:
        conn.request("PUT", uri, body=body, headers=headers)
        with conn.getresponse() as response:
            raw = response.read(native_access._LIMIT + 1)
            _require(len(raw) <= native_access._LIMIT
                     and response.getheader("Content-Length") in (None, str(len(raw))), "invalid_s3_length")
            return response.status, response.getheader("x-amz-version-id"), raw
    finally:
        conn.close()


def _control(cli, deployment, admin, project, *, strict_root=None):
    with native_pilot.robot(cli, admin) as (principal, token):
        def grant(role):
            auth._read(cli, "auth", "set", "repo", "data", role, principal, "--project", project,
                       token=admin)
        try:
            grant("repoWriter")
            if strict_root is not None:
                _native_put(strict_root, deployment, token, project, "writer")
            else:
                result = _write(cli, deployment, token, project, "put", "file", "data@master:/sentinel.txt",
                                "--file", "-", body=_PFS)
                _require(result.returncode == 0, "pfs_control_failed")
            first = _head(cli, admin, project, _PFS)
            _require(native_access._s3(None, principal, first) == "anonymous_rejected", "unsafe_gateway")
            status, version, body = _put(project, token, control=True)
            _require(status == 200, "s3_control_failed")
            target = _head(cli, admin, project, _S3)
            if strict_root is not None:
                # The fork returns the PFS commit ID in the successful PUT response.
                _require(version == target["commit"] and body == b"", "s3_control_receipt_mismatch")
            _require(first["commit"] != target["commit"]
                     and native_access._s3(token, principal, target) == "verified", "s3_readback_failed")
            return target
        finally:
            grant("none")


def _denied(result, message, *, create=False):
    prefixes = ("", "failed to create repo: ") if create else ("",)
    return result.returncode == 1 and not result.stdout and any(
        result.stderr == (error + prefix + message + "\n").encode()
        for error in ("", "error: ", "rpc error: code = PermissionDenied desc = ") for prefix in prefixes)


def _s3_denied(status, raw, project, message):
    if status not in (403, 500) or b"<!" in raw:
        return False
    root = ET.fromstring(raw.decode())
    fields = {child.tag: child.text for child in root}
    return (root.tag == "Error" and len(root) == len(fields) and not any(len(child) for child in root)
            and fields.get("Resource") == f"/master.data.{project}/canary.txt"
            and (status, fields.get("Code")) in ((403, "AccessDenied"), (500, "InternalError"))
            and fields.get("Message") == message)


def _probe(cli, deployment, name, token, target, *, strict_root=None):
    project = target["project"]
    principal = f"user:{name}@pam.local"
    create = (f"{principal} is not authorized to perform this operation - needs permissions "
              f"[PROJECT_CREATE_REPO] on PROJECT {project}. "
              "Run `pachctl auth roles-for-permission` to find roles that grant a given permission.")
    if strict_root is not None:
        cli = observer_access._user_cli(cli, name, True)
        receipt = native_review._receipt(strict_root, native_review.SCOPES[name][1])
        native_review._check_receipt(cli, token, principal, receipt, True)
    result = _write(cli, deployment, token, project, "create", "repo", "canary")
    _require(_denied(result, create, create=True), "create_denial_unconfirmed")
    row = dict(profile=name, project_role="projectViewer" if name == "reviewer" else None,
               repo_roles=[], create_repo="forbidden", pfs_put="forbidden", s3_put="forbidden")
    if strict_root is not None:
        _native_put(strict_root, deployment, token, project, name)
        uri = f"/master.data.{project}/canary.txt"
        _require(native_access._sanitized_s3_denial(uri, *_put(project, token)), "s3_denial_unconfirmed")
        native_review._check_receipt(cli, token, principal, receipt, True)
        row.update(s3_put="access_denied_403", signed_s3_before_after=True)
    else:
        write = native_access._denial(principal, target, "REPO_WRITE")
        result = _write(cli, deployment, token, project, "put", "file", "data@master:/canary.txt",
                        "--file", "-", body=_CANARY)
        _require(_denied(result, write), "pfs_denial_unconfirmed")
        status, _, raw = _put(project, token)
        _require(_s3_denied(status, raw, project, write), "s3_denial_unconfirmed")
    return row


def run(root, project, *, require_hidden=False, require_sanitized_s3=False):
    _require(type(require_hidden) is bool and type(require_sanitized_s3) is bool
             and require_hidden == require_sanitized_s3, "invalid_check_mode")
    _require(native_dispatch._TREE.fullmatch(project) and not os.path.lexists(root / project),
             "fresh_project_required")
    strict_root = root if require_sanitized_s3 else None
    if require_sanitized_s3:
        _helper(root)
        preflight = observer_access.check(root, require_hidden=True, require_sanitized_s3=True)
        _require(preflight.get("status") == "verified" and preflight.get("schema") == 3
                 and preflight.get("sanitized_s3_required") is True
                 and preflight.get("foreign_metadata_visible") is False
                 and preflight.get("server_git_commit") == observer_access._FORK_COMMIT,
                 "read_preflight_failed")
    cli, deployment, admin = native_pilot._admin(root)
    version = observer_access._version(cli, require_sanitized_s3=require_sanitized_s3)
    sessions = _sessions(root, cli, deployment, strict=require_sanitized_s3)
    projects = [row["project"]["name"] for row in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=admin))]
    _require("default" in projects and project not in projects, "fresh_project_required")
    directory = root / project
    directory.mkdir(mode=0o700)
    # CreateProject rejects an existing name. Never adopt a failed or ambiguous creation.
    auth._read(cli, "create", "project", project, token=admin)
    auth._read(cli, "create", "repo", "data", "--project", project, token=admin)
    _grants(cli, admin, project, sessions, require_hidden=require_hidden)
    target = _control(cli, deployment, admin, project, strict_root=strict_root)
    _grants(cli, admin, project, sessions, require_hidden=require_hidden)
    try:
        auth._read(cli, "auth", "set", "project", project, "projectViewer", _VIEWER, token=admin)
        _grants(cli, admin, project, sessions, viewer=True, require_hidden=require_hidden)
        checks = [_probe(cli, deployment, name, token, target, strict_root=strict_root)
                  for name, token in sessions.items()]
    finally:
        auth._read(cli, "auth", "set", "project", project, "none", _VIEWER, token=admin)
        _grants(cli, admin, project, sessions, require_hidden=require_hidden)
        _require(_head(cli, admin, project, _S3) == target, "changed_head")
    _require(native_pilot._admin(root) == (cli, deployment, admin)
             and _sessions(root, cli, deployment, strict=require_sanitized_s3) == sessions, "session_changed")
    result = dict(schema=1, status="verified", version=version, project=project, sentinel=target,
                  checks=checks, controls=["create_repo", "pfs_put", "s3_put"],
                  unchanged=True, viewer_removed=True, writer_revoked=True, dispatch_authorized=False)
    if require_sanitized_s3:
        observer_access._version(cli, require_sanitized_s3=True)
        result.update(schema=2, sanitized_s3_required=True, foreign_metadata_visible=False,
                      server_git_commit=observer_access._FORK_COMMIT, read_preflight_schema=3)
    save(directory / "observer-mutation.json", result)
    return result


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--probe-writes", action="store_true", required=True)
    parser.add_argument("--require-hidden-metadata", action="store_true",
                        help="Require hidden project and repository metadata with --require-sanitized-s3")
    parser.add_argument("--require-sanitized-s3", action="store_true",
                        help="Require the pinned fork and native write helper with --require-hidden-metadata")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        report = run(args.runtime.resolve(strict=True), args.project,
                     require_hidden=args.require_hidden_metadata, require_sanitized_s3=args.require_sanitized_s3)
    except auth.Blocked as exc:
        report = dict(status="blocked", reason=str(exc))
    except Exception:
        report = dict(status="blocked", reason="unverified_input_or_response")
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
