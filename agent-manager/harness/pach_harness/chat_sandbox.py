"""Isolate each Python or agent step in a disposable offline Docker Desktop container."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
from uuid import uuid4


_IMAGE = "python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
_DOCKER = ("docker", "--context", "desktop-linux")
_LABEL = "pam.chat.sandbox"
_USER = "65534:65534"
_LIMIT = 16 * 1024
_SECONDS = 10
_MEMORY = 128 * 1024 * 1024
_TMP = "rw,noexec,nosuid,nodev,size=16m,mode=1777"
_CLEANUP = "Sandbox removal could not be verified. Check Docker Desktop before trying again."
_UNAVAILABLE = "Sandbox unavailable. Check Docker Desktop and the local Python image."
_ID = re.compile("[0-9a-f]{64}")


class SandboxError(RuntimeError):
    """Public error. Never relay Docker diagnostics or inspection data."""


def _environment():
    # Ignore ambient Docker overrides and credentials. The CLI needs the local context.
    return {"HOME": str(Path.home()), "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin"}


def _docker(*args):
    try:
        return subprocess.run([*_DOCKER, *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=_environment(), timeout=6, check=True).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise SandboxError(_UNAVAILABLE) from None


def _command(*, actor=False):
    # An independent wall clock also limits the guest if the host broker disappears.
    seconds, program = _SECONDS, ["-"]
    if actor:
        from .chat_actor import _GUEST, _WALL
        seconds, program = _WALL, ["-c", _GUEST]
    return ["-i", "HOME=/tmp", "LANG=C.UTF-8", "PATH=/usr/local/bin:/usr/bin:/bin",
            "/usr/bin/timeout", "--signal=KILL", f"{seconds}s",
            "/usr/local/bin/python3", "-I", "-B", "-S", "-u", *program]


def _create(name, *, actor=False):
    cid = _docker("create", "--name", name, "--label", f"{_LABEL}={name}",
                  "--pull=never", "--platform=linux/arm64", "--rm", "--interactive",
                  "--network=none", "--ipc=none", "--read-only", "--user", _USER,
                  "--tmpfs", "/tmp:" + _TMP, "--workdir=/tmp", "--cap-drop=ALL",
                  "--security-opt=no-new-privileges", "--log-driver=none",
                  "--pids-limit=32", "--memory=128m", "--memory-swap=128m", "--cpus=0.5",
                  "--ulimit", "nofile=64:64", "--ulimit", "core=0:0", "--ulimit", "cpu=6:6",
                  "--entrypoint=/usr/bin/env", _IMAGE, *_command(actor=actor))
    if not _ID.fullmatch(cid):
        raise SandboxError(_UNAVAILABLE)
    return cid


def _verify(cid, name, *, actor=False):
    try:
        item, = json.loads(_docker("container", "inspect", cid))
        cfg, host = item["Config"], item["HostConfig"]
        limits = {u["Name"]: (u["Soft"], u["Hard"]) for u in host["Ulimits"]}
        valid = (
            item["Id"] == cid and item["Name"] == "/" + name and cfg["Labels"][_LABEL] == name
            and item["State"]["Status"] == "created" and cfg["Image"] == _IMAGE
            and cfg["Entrypoint"] == ["/usr/bin/env"] and cfg["Cmd"] == _command(actor=actor)
            and cfg["User"] == _USER and cfg["WorkingDir"] == "/tmp"
            and not item["Mounts"] and not host["Binds"] and host["Tmpfs"] == {"/tmp": _TMP}
            and host["NetworkMode"] == host["IpcMode"] == "none"
            and not host["PidMode"] and not host["Privileged"] and not host["CapAdd"]
            and not host["Devices"] and not host.get("DeviceRequests")
            and host["ReadonlyRootfs"] and host["AutoRemove"] and host["CapDrop"] == ["ALL"]
            and host["SecurityOpt"] == ["no-new-privileges"] and host["LogConfig"]["Type"] == "none"
            and host["Memory"] == host["MemorySwap"] == _MEMORY and host["NanoCpus"] == 500_000_000
            and host["PidsLimit"] == 32 and limits["nofile"] == (64, 64)
            and limits["core"] == (0, 0) and limits["cpu"] == (6, 6)
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise SandboxError("Docker did not confirm the requested sandbox isolation.")


def _remove(name, cid):
    # A lost create response may still have allocated a container. Identify it by
    # BOTH the random name and broker label. Never remove anything by name alone.
    try:
        for _ in range(3):
            found = _docker("container", "ls", "--all", "--no-trunc",
                            "--filter", f"label={_LABEL}={name}", "--format", "{{.ID}} {{.Names}}")
            if not found:
                return
            candidate, actual_name = found.split()
            if not _ID.fullmatch(candidate) or actual_name != name or (cid and cid != candidate):
                break
            try:
                _docker("container", "rm", "--force", "--volumes", candidate)
            except SandboxError:
                # AutoRemove may have finished concurrently. Confirm absence on the next poll.
                pass
            time.sleep(0.05)
    except (ValueError, SandboxError):
        pass
    raise SandboxError(_CLEANUP)


def _exchange(proc, source, check):
    """Bound both attached streams together without buffering the guest's entire output."""
    deadline = time.monotonic() + _SECONDS
    sent = 0
    stdout, stderr = bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        for stream, op, dest in ((proc.stdin, selectors.EVENT_WRITE, None),
                                 (proc.stdout, selectors.EVENT_READ, stdout),
                                 (proc.stderr, selectors.EVENT_READ, stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, op, dest)
        while selector.get_map() or proc.poll() is None:
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxError("Python exceeded the 10-second sandbox limit.")
            for key, _ in selector.select(min(0.05, remaining)):
                try:
                    if key.data is None:
                        sent += os.write(key.fd, source[sent:sent + 4096])
                        if sent == len(source):
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        chunk = os.read(key.fd, 4096)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif len(stdout) + len(stderr) + len(chunk) > _LIMIT:
                            raise SandboxError("Python exceeded the 16 KiB output limit.")
                        else:
                            key.data.extend(chunk)
                except BlockingIOError:
                    continue
                except OSError:
                    raise SandboxError(_UNAVAILABLE) from None
    check()
    if proc.returncode in (125, 126, 127) or proc.returncode < 0 or sent != len(source):
        raise SandboxError(_UNAVAILABLE)
    if proc.returncode == 137:
        raise SandboxError("Python was terminated by the sandbox.")
    return dict(stdout=stdout.decode(errors="replace"), stderr=stderr.decode(errors="replace"),
                exit_code=proc.returncode)


@contextmanager
def _attached(check, *, actor=False):
    """Create, inspect and attach one trusted command. Always check removal on exit."""
    check()
    endpoint = _docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint not in {f"unix://{Path.home()}/.docker/{p}/docker.sock" for p in ("run", "desktop")}:
        raise SandboxError("Select the local Docker Desktop engine for sandbox execution.")
    name = "pam-chat-" + uuid4().hex
    cid = None
    try:
        cid = _create(name, actor=actor)
        check()
        _verify(cid, name, actor=actor)
        check()
        try:
            process = subprocess.Popen([*_DOCKER, "start", "--attach", "--interactive", cid],
                                       env=_environment(), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if actor else subprocess.PIPE,
                                       bufsize=0)
        except OSError:
            raise SandboxError(_UNAVAILABLE) from None
        with process:
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        _remove(name, cid)


def run_python(code: str, check) -> dict:
    """Evaluate UTF-8 source once. Cancellation propagates after the removal check."""
    if (type(code) is not str or not code.strip() or "\0" in code or len(code) > _LIMIT
            or re.search(r"[\ud800-\udfff]", code) or len(code.encode()) > _LIMIT):
        raise SandboxError("Supply a nonempty Python program of at most 16 KiB.")
    started = time.monotonic()
    with _attached(check) as process:
        result = _exchange(process, code.encode(), check)
    result["elapsed_s"] = round(time.monotonic() - started, 3)
    return result
