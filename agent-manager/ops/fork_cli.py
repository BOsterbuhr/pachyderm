"""Qualify two local Darwin ARM64 pachctl builds and print a client-only report."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

OPS = Path(__file__).resolve().parent
sys.path.insert(0, str(OPS))
try:
    import fork_binary as binary
finally:
    sys.path.pop(0)


TARGET = "github.com/pachyderm/pachyderm/v2/src/server/cmd/pachctl"


def _pin():
    # The observer's real CLI test and this check must execute the same bytes.
    source = (OPS / "observer-put" / "cli_test.go").read_text(encoding="utf-8")
    revision, = re.findall(r'(?m)^[ \t]*cliRevision[ \t]*=[ \t]*"([a-f0-9]{40})"$', source)
    digest, = re.findall(r'(?m)^[ \t]*cliHash[ \t]*=[ \t]*"([a-f0-9]{64})"$', source)
    if revision != binary.REVISION:
        raise ValueError("wrong_pin")
    return digest


def _stage(first, second, staged, digest):
    left, right = binary._identity(first.lstat()), binary._identity(second.lstat())
    if left[:2] == right[:2] or left[2] != right[2]:
        raise ValueError("invalid_pair")

    def reader(path):
        return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")

    with reader(first) as a, reader(second) as b, staged.open("xb") as out:
        for stream, identity in ((a, left), (b, right)):
            if binary._identity(os.fstat(stream.fileno())) != identity:
                raise ValueError("file_changed")
            os.set_blocking(stream.fileno(), True)
        remaining = left[2]
        while remaining:
            size = min(remaining, 1024 * 1024)
            chunk = a.read(size)
            if len(chunk) != size or b.read(size) != chunk:
                raise ValueError("different_builds")
            out.write(chunk)
            remaining -= size
    # Only inspect and execute the approved private copy, never an input path.
    with staged.open("rb") as stream:
        copy = binary._identity(os.fstat(stream.fileno()))
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("unapproved_client")
        stream.seek(0)
        metadata = binary._metadata(stream)
    if binary._identity(first.lstat()) != left or binary._identity(second.lstat()) != right:
        raise ValueError("file_changed")
    if binary._identity(staged.lstat()) != copy:
        raise ValueError("copy_changed")
    return metadata


def _build_time(metadata):
    lines = metadata.splitlines()
    if lines[:2] != ["/dev/stdin: " + binary.TOOLCHAIN, "\tpath\t" + TARGET]:
        raise ValueError("wrong_target")
    settings = {}
    for line in lines[2:]:
        if line.startswith("\tpath\t"):
            raise ValueError("duplicate_path")
        if line.startswith("\tbuild\t"):
            key, sep, value = line[7:].partition("=")
            if not key or not sep or key in settings:
                raise ValueError("invalid_setting")
            settings[key] = value
    expected = dict(binary.EXPECTED, GOOS="darwin")
    date = settings.get("vcs.time", "")
    if not expected.items() <= settings.items() or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", date):
        raise ValueError("unverified_build")
    return date


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate_field")
    return result


def _version(staged, date):
    staged.chmod(0o500)
    home = staged.parent
    result = subprocess.run([str(staged), "version", "--client-only", "--raw"],
                            cwd=home, env=dict(HOME=str(home), PACH_CONFIG=str(home / "config")),
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    if result.returncode != 0 or result.stderr or len(result.stdout) > 4096:
        raise ValueError("client_failed")
    info = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=_unique)
    # Go omits the linker flags with -trimpath. Verify their actual values here.
    expected = dict(major=2, minor=12, micro=2, additional="-pam." + binary.REVISION[:12],
                    git_commit=binary.REVISION, git_tree_modified="false", build_date=date,
                    go_version=binary.TOOLCHAIN, platform="arm64")
    if info != expected or any(type(info[k]) is not int for k in ("major", "minor", "micro")):
        raise ValueError("version_mismatch")
    return expected


def qualify(first, second):
    digest = _pin()
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp).absolute() / "pachctl"
        date = _build_time(_stage(first, second, staged, digest))
        version = _version(staged, date)
    return dict(schema=1, status="verified", scope="local_cli_build_and_client_only_version",
                os="darwin", copies=2, sha256=digest, version=version, live_cluster=False,
                release_client_replaced=False, stage_authorized=False, production_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    args = parser.parse_args()
    try:
        result = qualify(args.first, args.second)
    except Exception:
        print(json.dumps(dict(status="blocked", reason="cli_comparison_failed")))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
