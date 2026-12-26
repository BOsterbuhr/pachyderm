"""Private single-host accounting for an explicitly identified OpenShell attempt."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile

from .models import parse_json


class LiveShellError(RuntimeError):
    """No trusted result. Never include raw CLI output or step data."""


class LiveShellCancelled(LiveShellError):
    """Host cancellation was observed. Execution may still have occurred."""


def _record(scope, state):
    data = dict(schema=1, scope=scope, state=state)
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest().encode() + b"\n" + raw


def _private(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise LiveShellError("expected a private regular attempt file")


class SandboxAttempt:
    """One non-reusable host key. Trust the private host, never a supplied marker."""

    def __init__(self, home, attempt_id, **scope):
        if not isinstance(attempt_id, str) or not re.fullmatch("[0-9a-f]{32}", attempt_id):
            raise LiveShellError("invalid OpenShell attempt ID")
        self.home = home
        self.scope = dict(scope, attempt_id=attempt_id)
        self.path = home / ("pam-" + attempt_id + ".attempt")

    @contextmanager
    def _directory(self):
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise LiveShellError("expected a private OpenShell home")
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def owner(self, *, new=False):
        # This file is a permanent launch fence. A crash releases the advisory
        # lock but can never make the same ID eligible for another launch.
        with self._directory() as directory:
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if new:
                flags |= os.O_CREAT | os.O_EXCL
            try:
                fd = os.open(self.path.stem + ".owner", flags, 0o600, dir_fd=directory)
            except FileExistsError:
                raise LiveShellError("attempt already reserved, do not resubmit") from None
            except OSError:
                raise LiveShellError("missing or unsafe attempt owner") from None
            try:
                _private(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LiveShellError("attempt is still active") from None
                if new:
                    os.fsync(fd)
                    os.fsync(directory)
                yield
            finally:
                os.close(fd)

    def _read(self, directory):
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.path.name, flags, dir_fd=directory), "rb") as stream:
                _private(stream.fileno())
                raw = stream.read(16385)
            state = parse_json(raw.split(b"\n", 1)[1].decode())["state"]
            if (len(raw) > 16384 or not isinstance(state, dict)
                    or _record(self.scope, state) != raw):
                raise LiveShellError("attempt record or scope mismatch")
            return state
        except (OSError, ValueError, TypeError, IndexError, KeyError, RecursionError):
            raise LiveShellError("missing or invalid attempt record") from None

    def _write(self, directory, state, *, new=False):
        # Publish a whole checked snapshot. The checksum detects corruption,
        # not malicious changes by the account that owns this directory.
        stream = tempfile.NamedTemporaryFile(dir=self.home, delete=False)
        try:
            with stream:
                stream.write(_record(self.scope, state))
                stream.flush()
                os.fsync(stream.fileno())
            if new:
                os.link(stream.name, self.path)
            else:
                os.replace(stream.name, self.path)
        finally:
            try:
                os.unlink(stream.name)
            except FileNotFoundError:
                pass
        os.fsync(directory)

    def start(self, *, name, nonce, step_sha256, policy_sha256):
        with self._directory() as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            self._write(directory, dict(
                phase="preflight", outcome="not_started", cleanup="not_required",
                cancel_requested=False, sandbox=name, nonce=nonce, sandbox_id=None,
                candidate_id=None, gateway=None, step_sha256=step_sha256,
                policy_sha256=policy_sha256), new=True)

    def update(self, *, cancel=False, finish=None, **changes):
        # Serialize only the short local transition. An independent caller can
        # request cancellation while the owner waits on a gateway RPC.
        with self._directory() as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            state = self._read(directory)
            if state["cancel_requested"] and changes.get("phase") in ("creating", "executing"):
                raise LiveShellCancelled("OpenShell attempt cancelled")
            if cancel and state["phase"] not in ("completed", "cancelled", "failed"):
                changes["cancel_requested"] = True
            state.update(changes)
            if finish is not None:
                if state["cancel_requested"]:
                    state["phase"] = "cancelled"
                elif finish:
                    state.update(phase="completed", outcome="succeeded")
                else:
                    state["phase"] = "failed"
            if changes or finish is not None:
                self._write(directory, state)
            return state

    def check_cancelled(self):
        if self.update()["cancel_requested"]:
            raise LiveShellCancelled("OpenShell attempt cancelled")

    def status(self):
        state = self.update()
        return dict(attempt_id=self.scope["attempt_id"],
                    **{k: v for k, v in state.items() if k not in ("gateway", "nonce")})
