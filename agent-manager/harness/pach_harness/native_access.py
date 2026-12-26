"""Read-only synthetic PFS and S3 checks for two Pachyderm 2.12.2 port forwards.

Run python3 -B -S -m pach_harness.native_access --runtime DIR --profile PRIVATE_JSON
from harness. Forward the same trusted pilot's pachd service to 127.0.0.1 ports
30650 (gRPC) and 30600 (S3). The private owner-only JSON file contains deployment_id,
principal (robot:pam-...), session_token (expires within 24 hours), own, foreign
and optionally sibling (another evidence repo under the same project as own).
Each object has project (pam-...), repo (evidence-a1 through evidence-a10), commit
(undashed UUIDv4), path (/report.md) and sha256. Check the same objects under their
owners separately. For sibling isolation run both child identities with own and
sibling reversed. For an ancestor use the child's object as own, omitting sibling.
Permission checks can precede object existence checks.

Only use short-lived synthetic pilot credentials. Neither plaintext connection
authenticates the server. This check never grants dispatch authority or verifies
issuer, audience, mutation denial or revocation.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from . import pach_auth as auth


_LIMIT = 16 * 1024
_S3_HOST = "127.0.0.1:30600"
_IO_ERRORS = (OSError, HTTPException, subprocess.SubprocessError)
_FIELDS = {"deployment_id", "principal", "session_token", "own", "foreign"}


def _profile(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        auth._require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                      and not info.st_mode & 0o077 and info.st_nlink == 1
                      and 0 < info.st_size <= 4096, "unsafe_profile")
        raw = stream.read(4097)
        auth._require(len(raw) == info.st_size, "unsafe_profile")
    profile = auth._object(raw)
    auth._require(profile.keys() == _FIELDS or
                  (profile.keys() == _FIELDS | {"sibling"} and profile["sibling"] is not None),
                  "invalid_profile")
    return profile


def _validate(target):
    # Both ParseCommit and the S3 bucket decoder require the UUIDv4 version nibble.
    rules = {"project": r"pam-[a-z0-9-]{0,27}[a-z0-9]", "repo": r"evidence-a(?:[1-9]|10)",
             "commit": r"[a-f0-9]{12}4[a-f0-9]{19}", "path": r"/report\.md",
             "sha256": r"[a-f0-9]{64}"}
    auth._require(type(target) is dict and target.keys() == rules.keys()
                  and all(type(target[k]) is str and re.fullmatch(v, target[k])
                          for k, v in rules.items()), "invalid_target")
    return target.copy()


def _preflight(runtime, deployment_id, principal, token):
    auth._require(isinstance(deployment_id, str) and re.fullmatch(r"[a-zA-Z0-9]{32}", deployment_id)
                  and isinstance(principal, str) and re.fullmatch(r"robot:pam-[a-z0-9-]{1,58}", principal)
                  and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token),
                  "invalid_profile")
    cli = Path(runtime).resolve(strict=True) / "bin/pachctl"
    auth._require(cli.is_file() and os.access(cli, os.X_OK), "pachctl_missing")
    raw = auth._read(cli, "version", "--raw", "--timeout", "5s").strip()
    client, end = json.JSONDecoder(object_pairs_hook=auth._unique).raw_decode(raw)
    for v in (client, auth._object(raw[end:])):
        auth._require(isinstance(v, dict) and v.get("additional", "") == ""
                      and [v.get(k) for k in ("major", "minor", "micro")] == [2, 12, 2],
                      "version_mismatch")
    # Reuse the native anonymous rejection check before exposing the scoped token.
    auth._read(cli, "auth", "whoami")
    cluster = auth._object(auth._read(cli, "inspect", "cluster", "--raw"))
    auth._require(cluster.get("deployment_id") == deployment_id and cluster.get("paused", False) is False
                  and cluster.get("pending_restart", False) is False, "cluster_mismatch")
    identity = auth._read(cli, "auth", "whoami", token=token)
    match = re.fullmatch(r'You are "([^"\n]+)"\nsession expires: (.+)\n', identity)
    auth._require(match and match[1] == principal, "principal_mismatch")
    now = datetime.now(timezone.utc)
    expiry = datetime.strptime(match[2], "%d %b %y %H:%M UTC").replace(tzinfo=timezone.utc)
    auth._require(now < expiry <= now + timedelta(hours=24), "invalid_session_ttl")
    return cli


def _denial(principal, target, permission):
    # src/auth/auth.go ErrNotAuthorized.Error and src/pfs/pfs.go Repo.AuthResource.
    return (f"{principal} is not authorized to perform this operation - needs permissions "
            f"[{permission}] on REPO {target['project']}/{target['repo']}. "
            "Run `pachctl auth roles-for-permission` to find roles that grant a given permission.")


def _digest(body, target):
    return ("verified" if 0 < len(body) <= _LIMIT and hashlib.sha256(body).hexdigest() == target["sha256"]
            else "mismatch")


def _download(cli, token, ref, project):
    # _read intentionally discards errors. A negative control needs raw stderr to
    # recognize one exact permission failure. Neither stream enters the report.
    context = {"pachd_address": "grpc://127.0.0.1:30650", "session_token": token}
    cli = auth._configure_cli(cli, context)
    config = {"v2": {"active_context": "pam", "metrics": False, "contexts": {"pam": context}}}
    with tempfile.TemporaryDirectory(prefix="pam-read-") as home:
        path = Path(home) / "config"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(config, stream)
        with tempfile.TemporaryFile(dir=home) as out, tempfile.TemporaryFile(dir=home) as err:
            result = subprocess.run([str(cli), "--no-color", "get", "file", ref, "--project", project],
                                    cwd=home, env={"HOME": home, "PACH_CONFIG": str(path)},
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=10)
            out.seek(0)
            err.seek(0)
            return result.returncode, out.read(_LIMIT + 1), err.read(4097)


def _pfs(cli, token, principal, target, positive):
    project, repo, commit, path = (target[k] for k in ("project", "repo", "commit", "path"))
    ref = f"{repo}@{commit}"
    if positive:
        info = auth._object(auth._read(cli, "inspect", "commit", ref, "--project", project,
                                      "--raw", token=token))
        pinned = info.get("commit")
        expected = {"project": {"name": project}, "type": "user", "name": repo}
        auth._require(isinstance(pinned, dict) and pinned.get("repo") == expected
                      and pinned.get("id") == commit and info.get("finished") and not info.get("error"),
                      "invalid_commit")
    code, body, err = _download(cli, token, f"{ref}:{path}", project)
    if code == 0:
        return _digest(body, target)
    if code != 1 or body:
        return "unverified"
    prefix = f"couldn't download {path} from {project}/{ref}: "
    detail = _denial(principal, target, "REPO_READ")
    if err in ((prefix + "get file: " + detail + "\n").encode(), (prefix + detail + "\n").encode()):
        return "forbidden"
    if err.startswith(prefix.encode()) and b"not found" in err:
        return "not_found"
    return "unavailable"


def _uri(target):
    # 2.12.2 GetObject sets response.Version from ?versionId but passes the
    # bucket's commit to ListFile and GetFileReadSeeker. Pin the bucket itself.
    return "/{commit}.master.{repo}.{project}{path}".format(**target)


def _headers(uri, token):
    # The native gateway uses the Pachyderm session token for both SigV4 keys.
    # Only a fixed GET with an unescaped allowlisted path and no query is supported.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/us-east-1/s3/aws4_request"
    empty = hashlib.sha256(b"").hexdigest()
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = (f"GET\n{uri}\n\nhost:{_S3_HOST}\nx-amz-content-sha256:{empty}\n"
                 f"x-amz-date:{stamp}\n\n{signed}\n{empty}")
    message = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + token).encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, message.encode(), "sha256").hex()
    return {"Host": _S3_HOST, "x-amz-date": stamp, "x-amz-content-sha256": empty,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={token}/{scope}, "
                             f"SignedHeaders={signed}, Signature={signature}"}


def _get(uri, token):
    # Direct HTTPConnection neither follows redirects nor inherits a proxy.
    conn = HTTPConnection("127.0.0.1", 30600, timeout=10)
    try:
        conn.request("GET", uri, headers=_headers(uri, token) if token else {})
        with conn.getresponse() as response:
            body = response.read(_LIMIT + 1)
            length = response.getheader("Content-Length")
            auth._require(len(body) <= _LIMIT and (length is None or length == str(len(body))),
                          "invalid_s3_length")
            return response.status, response.getheader("x-amz-version-id"), body
    finally:
        conn.close()


def _sanitized_s3_denial(uri, status, version, body):
    """Recognize the pinned s2 wire response. Anonymous requests can return it too."""
    if (status != 403 or version is not None or b"<!" in body
            or b"<?" in body.removeprefix(b'<?xml version="1.0" encoding="UTF-8"?>')):
        return False
    try:
        root = ET.fromstring(body.decode("utf-8"))
    except (ValueError, ET.ParseError):
        return False
    fields = {item.tag: item.text for item in root}
    request_id = fields.pop("RequestId", "") or ""
    return (root.tag == "Error" and len(root) == 4 and not root.attrib and not (root.text or "").strip()
            and not any(len(item) or item.attrib or (item.tail or "").strip() for item in root)
            and fields == dict(Code="AccessDenied", Message="Access Denied", Resource=uri)
            and re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}",
                             request_id) is not None)


def _s3(token, principal, target, *, require_sanitized=False):
    uri = _uri(target)
    status, version, body = _get(uri, token)
    if status == 200:
        return _digest(body, target) if version == target["commit"] else "mismatch"
    if require_sanitized and token and status == 403:
        return "access_denied_403" if _sanitized_s3_denial(uri, status, version, body) else "unverified"
    if status not in (403, 404, 500) or b"<!" in body:
        return "unavailable"
    try:
        root = ET.fromstring(body.decode("utf-8"))
    except (ValueError, ET.ParseError):
        return "unverified"
    fields = {item.tag: item.text for item in root}
    if (root.tag != "Error" or len(fields) != len(root) or fields.get("Resource") != uri
            or any(len(child) for child in root)):
        return "unverified"
    code, message = fields.get("Code"), fields.get("Message")
    if status == 404 and code in ("NoSuchBucket", "NoSuchKey", "NoSuchVersion"):
        return "not_found"
    if status == 403 and code == "AccessDenied" and message == "Access Denied" and token is None:
        return "anonymous_rejected"
    # Pinned s2 InternalError serializes err.Error() for a ListFile rejection.
    # A generic 500, a bad signature, or an expired credential never qualifies.
    if status == 500 and code == "InternalError" and token:
        if message == _denial(principal, target, "REPO_LIST_FILE"):
            return "forbidden"
    return "unavailable"


def _sample(probe, *args):
    try:
        return probe(*args)
    except _IO_ERRORS:
        return "unavailable"
    except (ValueError, RecursionError, auth.Blocked):
        return "unverified"


def _blocked(reason):
    return {"status": "blocked", "reason": reason, "dispatch_authorized": False}


def check(runtime, *, deployment_id, principal, session_token, own, foreign, sibling=None):
    """Sample one positive and all supplied negative paths without changing grants."""
    try:
        targets = {"own": _validate(own), "foreign": _validate(foreign)}
        auth._require(targets["own"]["project"] != targets["foreign"]["project"], "project_mismatch")
        if sibling is not None:
            targets["sibling"] = _validate(sibling)
            auth._require(targets["sibling"]["project"] == targets["own"]["project"]
                          and targets["sibling"]["repo"] != targets["own"]["repo"],
                          "sibling_mismatch")
        cli = _preflight(runtime, deployment_id, principal, session_token)
        pfs = {k: _sample(_pfs, cli, session_token, principal, v, k == "own")
               for k, v in targets.items()}
        s3 = dict.fromkeys(targets, "unverified")
        if _sample(_s3, None, principal, targets["own"]) == "anonymous_rejected":
            s3 = {k: _sample(_s3, session_token, principal, v) for k, v in targets.items()}
        expected = dict.fromkeys(targets, "forbidden")
        expected["own"] = "verified"
        result = _blocked("read_matrix_mismatch") if pfs != expected or s3 != expected else {
            "status": "verified", "dispatch_authorized": False}
        return {**result, "pfs": pfs, "s3": s3}
    except auth.Blocked as exc:
        return _blocked(str(exc))
    except (ValueError, RecursionError, *_IO_ERRORS):
        return _blocked("unverified_input_or_response")


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = check(args.runtime, **_profile(args.profile))
    except auth.Blocked as exc:
        report = _blocked(str(exc))
    except (OSError, ValueError, RecursionError):
        report = _blocked("invalid_profile")
    print(json.dumps(report))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
