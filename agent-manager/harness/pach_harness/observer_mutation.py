"""Opt-in, synthetic projectViewer write probes on a fresh local pilot project."""

from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from . import local_login, native_access, native_dispatch, native_pilot, native_setup, observer_access
from . import pach_auth as auth
from .dispatch_demo import save
from .pach_auth import _require


_VIEWER = "user:reviewer@pam.local"
_PFS = b"pilot pfs sentinel\n"
_S3 = b"pilot s3 sentinel\n"
_CANARY = b"synthetic canary\n"


def _sessions(root, cli, deployment):
    return {name: local_login._session(cli, deployment, root / "native" / f"{name}-session.json",
                                       name + "@pam.local") for name in ("reviewer", "peer")}


def _repo(project):
    return dict(project=dict(name=project), name="data", type="user")


def _grants(cli, admin, project, sessions, *, viewer=False):
    flags = ("--project", project)
    expected = ["pach:root: [projectOwner]"]
    if viewer:
        expected.append(_VIEWER + ": [projectViewer]")
    bindings = auth._read(cli, "auth", "get", "project", project, token=admin)
    repo = auth._read(cli, "auth", "get", "repo", "data", *flags, token=admin)
    _require(sorted(bindings.splitlines()) == sorted(expected)
             and repo.splitlines() == ["pach:root: [repoOwner]"], "unexpected_bindings")
    for name, token in sessions.items():
        own = viewer and name == "reviewer"
        observer_access._permissions(cli, token, "project", project, viewer=own)
        observer_access._permissions(cli, token, "repo", "data", *flags)
        info = auth._object(auth._read(cli, "inspect", "project", project, "--raw", token=token))
        _require(info.get("project") == dict(name=project), "wrong_project")
        auth._permissions(info, "projectViewer" if own else None, {"PROJECT_LIST_REPO"} if own else set())
        info = auth._object(auth._read(cli, "inspect", "repo", "data", *flags, "--raw", token=token))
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
        local_login._write(path, local_login._config(deployment, token))
        return subprocess.run([str(cli), "--no-color", *args, "--project", project], cwd=home,
                              env={"HOME": home, "PACH_CONFIG": str(path)}, input=body,
                              capture_output=True, timeout=10)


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
            return response.status, raw
    finally:
        conn.close()


def _control(cli, deployment, admin, project):
    with native_pilot.robot(cli, admin) as (principal, token):
        def grant(role):
            auth._read(cli, "auth", "set", "repo", "data", role, principal, "--project", project,
                       token=admin)
        try:
            grant("repoWriter")
            result = _write(cli, deployment, token, project, "put", "file", "data@master:/sentinel.txt",
                            "--file", "-", body=_PFS)
            _require(result.returncode == 0, "pfs_control_failed")
            first = _head(cli, admin, project, _PFS)
            _require(native_access._s3(None, principal, first) == "anonymous_rejected", "unsafe_gateway")
            status, _ = _put(project, token, control=True)
            _require(status == 200, "s3_control_failed")
            target = _head(cli, admin, project, _S3)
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


def _probe(cli, deployment, name, token, target):
    project = target["project"]
    principal = f"user:{name}@pam.local"
    create = (f"{principal} is not authorized to perform this operation - needs permissions "
              f"[PROJECT_CREATE_REPO] on PROJECT {project}. "
              "Run `pachctl auth roles-for-permission` to find roles that grant a given permission.")
    write = native_access._denial(principal, target, "REPO_WRITE")
    result = _write(cli, deployment, token, project, "create", "repo", "canary")
    _require(_denied(result, create, create=True), "create_denial_unconfirmed")
    result = _write(cli, deployment, token, project, "put", "file", "data@master:/canary.txt",
                    "--file", "-", body=_CANARY)
    _require(_denied(result, write), "pfs_denial_unconfirmed")
    _require(_s3_denied(*_put(project, token), project, write), "s3_denial_unconfirmed")
    return dict(profile=name, project_role="projectViewer" if name == "reviewer" else None,
                repo_roles=[], create_repo="forbidden", pfs_put="forbidden", s3_put="forbidden")


def run(root, project):
    _require(native_dispatch._TREE.fullmatch(project) and not os.path.lexists(root / project),
             "fresh_project_required")
    cli, deployment, admin = native_pilot._admin(root)
    versions = list(native_setup._objects(auth._read(cli, "version", "--raw", "--timeout", "5s")))
    _require(len(versions) == 2 and all(v.get("additional", "") == "" and
             [v.get(k) for k in ("major", "minor", "micro")] == [2, 12, 2] for v in versions),
             "version_mismatch")
    sessions = _sessions(root, cli, deployment)
    projects = [row["project"]["name"] for row in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=admin))]
    _require("default" in projects and project not in projects, "fresh_project_required")
    directory = root / project
    directory.mkdir(mode=0o700)
    # CreateProject rejects an existing name. Never adopt a failed or ambiguous creation.
    auth._read(cli, "create", "project", project, token=admin)
    auth._read(cli, "create", "repo", "data", "--project", project, token=admin)
    _grants(cli, admin, project, sessions)
    target = _control(cli, deployment, admin, project)
    _grants(cli, admin, project, sessions)
    try:
        auth._read(cli, "auth", "set", "project", project, "projectViewer", _VIEWER, token=admin)
        _grants(cli, admin, project, sessions, viewer=True)
        checks = [_probe(cli, deployment, name, token, target) for name, token in sessions.items()]
    finally:
        auth._read(cli, "auth", "set", "project", project, "none", _VIEWER, token=admin)
        _grants(cli, admin, project, sessions)
        _require(_head(cli, admin, project, _S3) == target, "changed_head")
    _require(native_pilot._admin(root) == (cli, deployment, admin)
             and _sessions(root, cli, deployment) == sessions, "session_changed")
    result = dict(schema=1, status="verified", version="2.12.2", project=project, sentinel=target,
                  checks=checks, controls=["create_repo", "pfs_put", "s3_put"],
                  unchanged=True, viewer_removed=True, writer_revoked=True, dispatch_authorized=False)
    save(directory / "observer-mutation.json", result)
    return result


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--probe-writes", action="store_true", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        report = run(args.runtime.resolve(strict=True), args.project)
    except auth.Blocked as exc:
        report = dict(status="blocked", reason=str(exc))
    except Exception:
        report = dict(status="blocked", reason="unverified_input_or_response")
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
