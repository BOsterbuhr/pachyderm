"""Standalone offline guest guard, embedded as a fixed Kubernetes command.

This file runs only in the disposable Pod. It contains no credential or client.
Only the child runs model-supplied code, after the additional seccomp filter.
"""
import base64
import ctypes as ct
import errno
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import zlib


class Filter(ct.Structure):
    _fields_ = [("code", ct.c_ushort), ("jt", ct.c_ubyte), ("jf", ct.c_ubyte), ("k", ct.c_uint)]


class Program(ct.Structure):
    _fields_ = [("length", ct.c_ushort), ("filter", ct.POINTER(Filter))]


def _filter(machine):
    # Native Linux ABIs only. Reject compat, x32 and high syscall numbers.
    # No sockets are inherited. Forbid socket creation, process group escape,
    # cross-process memory and fd access, plus io_uring's alternative APIs.
    if machine == "aarch64":
        arch = 0xC00000B7
        deny = [97, 117, 154, 157, *range(198, 213), 242, 268, 269, 270, 271, 280]
    elif machine == "x86_64":
        arch = 0xC000003E
        deny = [*range(41, 56), 101, 109, 112, 272, 288, 299, 307, 308, 310, 311, 321]
    else:
        raise RuntimeError("Unsupported guest architecture")
    deny.extend([425, 426, 427, 438])
    # Classic BPF. Load seccomp_data.arch, require a match, then load .nr.
    kill = Filter(0x06, 0, 0, 0x80000000)
    rule = [Filter(0x20, 0, 0, 4), Filter(0x15, 1, 0, arch), kill,
            Filter(0x20, 0, 0, 0), Filter(0x35, 0, 1, 512), kill]
    for nr in deny:
        rule.extend((Filter(0x15, 0, 1, nr), Filter(0x06, 0, 0, 0x50000 | errno.EPERM)))
    rule.append(Filter(0x06, 0, 0, 0x7fff0000))
    return Program(len(rule), (Filter * len(rule))(*rule))


def _prctl(option, arg, ptr=None):
    if ct.CDLL(None, use_errno=True).prctl(option, arg, ptr, 0, 0) != 0:
        raise RuntimeError("Guest policy unavailable")


def _restrict(seconds):
    # Called after setsid in the single-threaded guest, before exec.
    for key, limit in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_NOFILE, 64),
                       (resource.RLIMIT_NPROC, 24), (resource.RLIMIT_FSIZE, 65536),
                       (resource.RLIMIT_CPU, seconds + 1), (resource.RLIMIT_AS, 128 << 20)):
        resource.setrlimit(key, (limit, limit))
    program = _filter(os.uname().machine)
    _prctl(38, 1)  # PR_SET_NO_NEW_PRIVS
    _prctl(22, 2, ct.byref(program))  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
        try:
            socket.socket(family).close()
        except PermissionError:
            continue
        raise RuntimeError("Guest network isolation unavailable")


def _files(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        return _collect(fd)
    finally:
        os.close(fd)


def _collect(folder):
    files = {}
    budget = 16384
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name == '.source':
                continue
            if len(files) >= 8 or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", entry.name):
                raise ValueError
            # Reject symlinks, named pipes and devices without following them.
            if not entry.is_file(follow_symlinks=False):
                raise ValueError
            fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
                raw = f.read(budget + 1)
            if len(raw) > budget or b"\x00" in raw:
                raise ValueError
            files[entry.name] = raw.decode()
            budget -= len(raw)
    return files


def _read(f):
    f.seek(0)
    raw = f.read(2049)
    text = raw.decode(errors="replace").replace("\x00", "?")
    if len(text.encode()) <= 2048:
        return text
    return text.encode()[:2020].decode(errors="ignore") + "\n[truncated]"


def _error(message, status=125):
    return dict(exit_code=status, files={}, stdout="", stderr=message)


def _command(language):
    # Closed stdin must not turn "read n; echo $((n+1))" into a successful
    # calculation from zero. Scripts may handle failures explicitly.
    return {"python": [sys.executable, "-E", "-s", "-S", "-B", ".source"],
            "shell": ["/bin/sh", "-eu", ".source"]}[language]


def _execute(task):
    _prctl(4, 0)  # PR_SET_DUMPABLE blocks guest access to the guard's /proc descriptors.
    work = Path("/tmp/work")
    work.mkdir(mode=0o700)
    for name, data in task["files"].items():
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", name):
            raise ValueError
        (work / name).write_bytes(data.encode())
    (work / ".source").write_bytes(task["code"].encode())
    command = _command(task["language"])
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8"}
    seconds = task["timeout"]
    with tempfile.TemporaryFile(dir="/tmp") as out, tempfile.TemporaryFile(dir="/tmp") as err:
        with subprocess.Popen(command, cwd=work, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                              env=env, close_fds=True, start_new_session=True,
                              preexec_fn=lambda: _restrict(seconds)) as proc:
            try:
                status = proc.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                return _error("Sandbox time limit exceeded.", 124)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        try:
            return dict(exit_code=status, stdout=_read(out), stderr=_read(err), files=_files(work))
        except (OSError, ValueError):
            return _error("Return at most eight flat UTF-8 files totaling 16 KiB.")


def _encode(result):
    raw = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
    data = base64.b64encode(zlib.compress(raw, 9))
    # Never let kubelet truncate a partial response into something ambiguous.
    if len(raw) > 32768 or len(data) > 4000:
        return _encode(_error("Sandbox result exceeds the compressed output limit. Reduce files or logs."))
    return data


def main():
    payload = json.loads(Path('/input/request').read_bytes())
    if (os.environ["POD_UID"] != payload["pod"] or os.geteuid() == 0
            or Path("/var/run/secrets/kubernetes.io/serviceaccount").exists()):
        raise SystemExit(2)
    result = _execute(payload["request"])
    Path('/dev/termination-log').write_bytes(_encode(result))


if __name__ == "__main__":
    main()
