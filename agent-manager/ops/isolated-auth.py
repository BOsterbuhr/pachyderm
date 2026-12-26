"""Run native synthetic file-reader checks in ephemeral, loopback-only containers."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile


IMAGE = "pachyderm/postgresql@sha256:1070cba5e0e7c752f0b6de6eedcc151f0b3106e0d8ab92053340c459c028a7f5"
TESTS = ("TestRestrictedFileReader", "TestRestrictedS3FileReader", "TestMetadataFlagOff",
         "TestRestrictedCommitSetWait")
PACKAGE = "./src/server/auth/server/testing"
DOCKER = ("docker", "--context", "desktop-linux")
SCRIPT = r"""
set -euo pipefail
umask 077
[[ $2 =~ ^[0-9a-f]{32}$ ]]
[[ $(id -u) != 0 && -r /sys/class/net/lo/flags && $(wc -l </proc/net/route) == 1 ]]
for flags in /sys/class/net/*/flags; do
  if [[ $flags == /sys/class/net/lo/flags ]]; then
    (( $(cat "$flags") & 1 ))
  else
    (( ! ($(cat "$flags") & 1) ))
  fi
done
mkdir /tmp/native
cd /tmp/native
export PATH=/usr/lib/postgresql/13/bin:$PATH HOME=$PWD
cat >suite
chmod 700 suite
initdb -U postgres --no-sync -A trust --locale=C -E UTF8 -D db >/dev/null
pg_ctl -D db -o "-k /tmp/native -c listen_addresses=127.0.0.1 -c shared_buffers=16MB" -l pg.log -w start >/dev/null
trap 'pg_ctl -D db -m fast -w stop >/dev/null' EXIT
createdb -h /tmp/native -U postgres "pamtest_$2"
createdb -h /tmp/native -U postgres "pamidentity_$2"
env -i HOME="$PWD" PATH="$PATH" TMPDIR=/tmp GOMAXPROCS=3 PAM_ISOLATED_AUTH_TEST=1 PAM_AUTH_RUN_ID="$2" \
  ./suite -test.count=1 -test.timeout=100s -test.v -test.run="^$1$"
"""


def require(ok, code):
    if not ok:
        raise ValueError(code)


def call(*cmd, **options):
    return subprocess.run(cmd, check=True, capture_output=True, **options).stdout


def isolated(binary, test):
    require(test in TESTS, "invalid_case")
    label = "pam.native-auth=" + secrets.token_hex(16)
    with tempfile.TemporaryDirectory() as scratch:
        cid = Path(scratch) / "id"
        try:
            with binary.open("rb") as stream:
                output = call(*DOCKER, "run", "--rm", "-i", "--pull=never", "--network=none",
                              "--read-only", "--user=1000:0", "--cap-drop=ALL", "--pids-limit=256",
                              "--security-opt=no-new-privileges", "--log-driver=none", "--memory=1536m",
                              "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=900m",
                              "--cidfile", str(cid), "--label", label, "--entrypoint=/bin/bash",
                              IMAGE, "-c", SCRIPT, "native", test, secrets.token_hex(16),
                              stdin=stream, timeout=145)
            verify_output(output, test)
            require(cid.is_file() and re.fullmatch("[0-9a-f]{64}", cid.read_text().strip()),
                    "container_id_unconfirmed")
        finally:
            def matching():
                return call(*DOCKER, "ps", "-aq", "--no-trunc", "--filter", "label=" + label,
                            timeout=15).decode().split()
            ids = matching()
            if ids:
                require(cid.is_file() and ids == [cid.read_text().strip()]
                        and re.fullmatch("[0-9a-f]{64}", ids[0]), "cleanup_unconfirmed")
                call(*DOCKER, "rm", "--force", ids[0], timeout=30)
                require(not matching(), "cleanup_unconfirmed")


def verify_output(raw, test):
    lines = raw.splitlines()
    require(test in TESTS and lines and lines[-1] == b"PASS"
            and lines.count(b"=== RUN   " + test.encode()) == 1
            and sum(line.startswith(b"--- PASS: " + test.encode() + b" (") for line in lines) == 1
            and not any(line.lstrip().startswith((b"--- SKIP:", b"--- FAIL:")) for line in lines),
            "test_incomplete")


def run(checkout):
    def git(*args):
        return call("git", *args, cwd=checkout, timeout=30).decode().strip()

    rev = git("rev-parse", "HEAD")
    require(re.fullmatch("[a-f0-9]{40}", rev) and not git("status", "--porcelain"), "unclean_source")
    env = {**os.environ, "GOOS": "linux", "GOARCH": "arm64", "GOARM64": "v8.0", "CGO_ENABLED": "0",
           "GOTOOLCHAIN": "local", "GOFLAGS": "", "GOWORK": "off"}
    with tempfile.TemporaryDirectory() as scratch:
        binary = Path(scratch) / "suite"
        call("go", "test", "-c", "-p", "4", "-mod=readonly", "-trimpath", "-o", str(binary),
             PACKAGE, cwd=checkout, env=env, timeout=600)
        require(git("rev-parse", "HEAD") == rev and not git("status", "--porcelain"), "source_changed")
        toolchain = call("go", "env", "GOVERSION", cwd=checkout, env=env, timeout=10).decode().strip()
        require(re.fullmatch(r"go1\.\d+\.\d+", toolchain), "unverified_toolchain")
        digest = sha256()
        with binary.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        for test in TESTS:
            isolated(binary, test)
    return dict(schema=1, status="verified", mode="isolated", source=rev, image=IMAGE,
                toolchain=toolchain, suite_sha256=digest.hexdigest(), tests=list(TESTS),
                cleanup="confirmed", live_cluster=False, gateway_deployed=False,
                stage_authorized=False, production_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = run(args.checkout.resolve(strict=True))
    except (OSError, ValueError, subprocess.SubprocessError):
        result = dict(status="blocked", reason="native_tests_or_cleanup_unverified")
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(result["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
