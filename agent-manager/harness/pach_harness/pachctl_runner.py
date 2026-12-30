"""Run one validated pachctl command with the operator's existing CLI environment."""
from contextlib import suppress
import math
import os
import selectors
import signal
import subprocess
import time


_MAX_OUTPUT = 32 << 10
_MAX_DIAGNOSTIC = 8192
_UNCERTAIN = "Outcome uncertain. Inspect cluster state before retrying a write."


class CommandError(RuntimeError):
    """Safe for MCP replies. Never pass through command arguments or diagnostic text."""


def _failure(stderr):
    message = stderr.lower()
    for reason, hints in (
        ("authentication required", (b"unauthenticated", b"not signed in", b"not logged in")),
        ("permission denied", (b"permission denied", b"permissiondenied", b"not authorized", b"forbidden")),
        ("already exists", (b"already exists", b"alreadyexists")),
        ("not found", (b"not found", b"notfound", b"does not exist")),
        ("invalid arguments", (b"invalid argument", b"invalidargument", b"unknown flag", b"usage:")),
        ("connection failed", (b"connection refused", b"unavailable", b"connection error", b"no such host")),
        ("deadline exceeded", (b"deadline exceeded", b"deadlineexceeded", b"timeout")),
    ):
        if any(hint in message for hint in hints):
            return f"pachctl failed ({reason}). " + _UNCERTAIN
    return "pachctl failed. " + _UNCERTAIN


def _exchange(proc, data, deadline):
    # Drain both outputs while sending stdin. A command can fill its diagnostic
    # pipe before reading any input, including on an early validation failure.
    sent = 0
    stdout, stderr = bytearray(), bytearray()
    with selectors.DefaultSelector() as io:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
        io.register(proc.stdout, selectors.EVENT_READ, stdout)
        io.register(proc.stderr, selectors.EVENT_READ, stderr)
        if data:
            io.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            proc.stdin.close()
        while io.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            for key, _ in io.select(remaining):
                try:
                    if key.fileobj is proc.stdin:
                        try:
                            sent += os.write(key.fd, data[sent:sent + 4096])
                            if sent < len(data):
                                continue
                        except BrokenPipeError:
                            pass  # Preserve the CLI's failure category if available.
                    else:
                        chunk = os.read(key.fd, 8192)
                        if chunk:
                            if key.data is stdout:
                                if len(stdout) + len(chunk) > _MAX_OUTPUT:
                                    raise CommandError("pachctl output exceeded 32 KiB. " + _UNCERTAIN)
                                stdout.extend(chunk)
                            else:
                                stderr.extend(chunk[:_MAX_DIAGNOSTIC - len(stderr)])
                            continue
                except BlockingIOError:
                    continue
                io.unregister(key.fileobj)
                key.fileobj.close()
    # The process may outlive all of its pipes.
    if proc.wait(timeout=max(0, deadline - time.monotonic())):
        raise CommandError(_failure(stderr))
    if sent != len(data):
        raise CommandError("pachctl closed its input early. " + _UNCERTAIN)
    return bytes(stdout)


def run(binary: str, argv: list[str], stdin: bytes, *, timeout: float = 30) -> bytes:
    """Execute directly once. The caller owns the command and flag allowlist."""
    if not os.path.isabs(binary) or not math.isfinite(timeout) or timeout <= 0:
        raise CommandError("Expected an absolute pachctl path and a positive timeout.")
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen([binary, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
    except (OSError, ValueError):
        raise CommandError("Could not start pachctl. Check the configured executable.") from None
    with proc:
        try:
            return _exchange(proc, stdin, deadline)
        except (TimeoutError, subprocess.TimeoutExpired):
            raise CommandError("pachctl timed out. " + _UNCERTAIN) from None
        except OSError:
            raise CommandError("pachctl communication failed. " + _UNCERTAIN) from None
        finally:
            if proc.returncode is None:
                # Close any helpers sharing the pipes as well as the CLI. Popen's
                # context manager closes descriptors and reaps our child.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
