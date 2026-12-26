"""Compare two local pachd builds without executing them or recording private paths."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess


REVISION = "5a46d3789603f3451b8f50a3bee946eea50a28cb"
TARGET = "github.com/pachyderm/pachyderm/v2/src/server/cmd/pachd"
TOOLCHAIN = "go1.24.2"
EXPECTED_SHA256 = "35888fcaa5457a8c4d5fc00b927630f208ef98b1df03221985fdef1a28f6e80f"
EXPECTED = {
    "-trimpath": "true",
    "CGO_ENABLED": "0",
    "GOARCH": "arm64",
    "GOARM64": "v8.0",
    "GOOS": "linux",
    "vcs": "git",
    "vcs.revision": REVISION,
    "vcs.modified": "false",
}


def describe(path):
    raw = subprocess.run(["go", "version", "-m", str(path.resolve(strict=True))],
                         capture_output=True, check=True, text=True, timeout=20).stdout.splitlines()
    if not raw or not raw[0].endswith(": " + TOOLCHAIN) or raw[1:2] != ["\tpath\t" + TARGET]:
        raise ValueError("wrong_target")
    metadata = {}
    for line in raw[2:]:
        if line.startswith("\tbuild\t"):
            key, _, value = line[7:].partition("=")
            if key in metadata:
                raise ValueError("duplicate_build_setting")
            metadata[key] = value
    if not EXPECTED.items() <= metadata.items():
        raise ValueError("unverified_build")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(target=TARGET, toolchain=TOOLCHAIN, settings=EXPECTED,
                sha256=digest, size=path.stat().st_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    args = parser.parse_args()
    try:
        if args.first.samefile(args.second):
            raise ValueError("same_file")
        one, two = describe(args.first), describe(args.second)
        if one != two or one["sha256"] != EXPECTED_SHA256:
            raise ValueError("different_builds")
    except (OSError, subprocess.SubprocessError, ValueError):
        print(json.dumps(dict(status="blocked", reason="build_comparison_failed")))
        return 1
    print(json.dumps(dict(schema=1, status="verified", comparison="two local binaries",
                          deployed=False, **one), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
