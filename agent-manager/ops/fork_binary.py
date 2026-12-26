"""Check local fork pachd binaries without executing them or returning host paths."""
import hashlib
import os
from pathlib import Path
import selectors
import stat
import subprocess
import time


REVISION = "23ebd2e584d49fcefac989a76971d35ec025db9b"
TARGET = "github.com/pachyderm/pachyderm/v2/src/server/cmd/pachd"
TOOLCHAIN = "go1.24.2"
EXPECTED_SHA256 = "42c88faaa821df309989c6a795ba1291f875cfc36de78b858a02dc99d9851c90"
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
_MAX_BINARY = 256 << 20
_MAX_METADATA = 1 << 20
_TIMEOUT = 20


def _metadata(stream):
    # Read the open file through stdin. A rename cannot redirect the Go
    # inspector to another binary. Keep tool diagnostics and paths private.
    env = dict(PATH=os.environ.get("PATH", os.defpath), GOENV="off", GOWORK="off",
               GOTOOLCHAIN="local", GOPROXY="off")
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    with subprocess.Popen(["go", "version", "-m", "/dev/stdin"], stdin=stream,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/", env=env) as proc:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not ready.select(remaining):
                        raise ValueError("timeout")
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > _MAX_METADATA:
                        raise ValueError("oversize")
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise ValueError("inspection_failed")
        finally:
            if proc.poll() is None:
                proc.kill()
    return data.decode("utf-8")


def _verify(metadata):
    lines = metadata.splitlines()
    if lines[:2] != ["/dev/stdin: " + TOOLCHAIN, "\tpath\t" + TARGET]:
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
    if not EXPECTED.items() <= settings.items():
        raise ValueError("unverified_build")


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_BINARY:
        raise ValueError("invalid_binary")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _describe(path, identity):
    # O_NONBLOCK prevents a substituted FIFO from blocking the open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if _identity(os.fstat(fd)) != identity:
            raise ValueError("file_changed")
        os.set_blocking(fd, True)
        _verify(_metadata(stream))
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if _identity(os.fstat(fd)) != identity or _identity(path.lstat()) != identity:
            raise ValueError("file_changed")
    return dict(target=TARGET, toolchain=TOOLCHAIN, settings=EXPECTED.copy(),
                sha256=digest, size=identity[2])


def describe(path: Path) -> dict:
    """Verify embedded build metadata and measure a single regular file."""
    try:
        return _describe(path, _identity(path.lstat()))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("fork_binary_rejected") from None


def compare(first: Path, second: Path) -> dict:
    """Require two distinct files matching the same build report and approved hash."""
    try:
        left, right = _identity(first.lstat()), _identity(second.lstat())
        if left[:2] == right[:2]:
            raise ValueError("same_file")
        one, two = _describe(first, left), _describe(second, right)
        if one != two or one["sha256"] != EXPECTED_SHA256 or _identity(first.lstat()) != left:
            raise ValueError("different_builds")
        return one
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("fork_binary_comparison_failed") from None
