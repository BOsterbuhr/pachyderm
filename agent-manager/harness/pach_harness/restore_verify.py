"""Read one synthetic report from an isolated, already restored Pachyderm 2.12.2.

Use the restore-only host's trusted loopback forward on 30650. See ops/restore.md.
This command never initiates a restore, changes grants or releases work.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import pach_auth as auth
from .live_pach import PachError, RobotCredentials, _MAX_REPORT, _PILOT
from .native_access import _validate
from .pilot import TRANSFORM
from .reconcile import Observer


def _private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        auth._require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                      and stat.S_IMODE(info.st_mode) in (0o400, 0o600) and info.st_nlink == 1
                      and 0 < info.st_size <= 4096, "unsafe_record")
        raw = stream.read(4097)
    auth._require(len(raw) == info.st_size, "record_changed")
    return raw


def _expected(pin, manifest, robot):
    trusted = auth._object(_private(pin))
    auth._require(trusted.keys() == {"source_deployment_id", "restored_deployment_id", "project",
                                     "repo", "principal", "manifest_sha256"}
                  and all(type(v) is str for v in trusted.values()), "invalid_pin")
    source, restored = trusted["source_deployment_id"], trusted["restored_deployment_id"]
    auth._require(re.fullmatch(r"[A-Za-z0-9]{32}", source) and source != restored
                  and restored == robot.deployment_id and trusted["project"] == robot.project
                  and trusted["principal"] == robot.principal, "restore_scope_mismatch")

    # Verify the exact, independently pinned bytes before trusting any target fields.
    raw = _private(manifest)
    auth._require(hashlib.sha256(raw).hexdigest() == trusted["manifest_sha256"], "manifest_mismatch")
    record = auth._object(raw)
    auth._require(record.keys() == {"source_deployment_id", "inventory_sha256", "project", "repo",
                                    "commit", "path", "size", "sha256"}
                  and record["source_deployment_id"] == source and record["project"] == trusted["project"]
                  and record["repo"] == trusted["repo"] and type(record["size"]) is int
                  and 0 < record["size"] <= _MAX_REPORT and isinstance(record["inventory_sha256"], str)
                  and re.fullmatch(r"[0-9a-f]{64}", record["inventory_sha256"]), "invalid_manifest")
    _validate({k: record[k] for k in ("project", "repo", "commit", "path", "sha256")})
    return trusted, record


def _executable(runtime):
    root = Path(runtime).absolute()
    for directory in (root, root / "bin"):
        info = directory.lstat()
        auth._require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                      and not info.st_mode & 0o022, "unsafe_runtime")
    cli = root / "bin/pachctl"
    info = cli.lstat()
    auth._require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                  and not info.st_mode & 0o022 and os.access(cli, os.X_OK), "unsafe_pachctl")
    return str(cli)


def verify(runtime, *, pin, manifest, robot):
    """Check the restore endpoint only. Trust comes from the host pin, never the copy."""
    credentials = RobotCredentials.from_file(robot)
    trusted, record = _expected(pin, manifest, credentials)
    # Observer denies writes. The authenticated transport rechecks anonymous rejection,
    # deployment, principal and expiry before every PFS operation.
    reader = Observer(_PILOT, project=trusted["project"], image=TRANSFORM,
                      pachctl=_executable(runtime), credentials=credentials, timeout=10)
    reader._read(trusted["repo"], record["commit"], record["path"], (record["size"], record["sha256"]))
    return {"status": "verified_read_only", "scope": "one_pfs_report",
            "manifest_sha256": trusted["manifest_sha256"], "decision": "HOLD",
            "dispatch_authorized": False}


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    for name in ("runtime", "pin", "manifest", "robot"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = verify(**vars(args))
    except (PachError, auth.Blocked, OSError, ValueError, RecursionError):
        # Never expose paths, credentials, file data or remote error text.
        print(json.dumps({"status": "unverified", "decision": "HOLD", "dispatch_authorized": False}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
