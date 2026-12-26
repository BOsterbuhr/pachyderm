"""Recover one synthetic broker result from a trusted private host directory."""

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import stat

from .broker_step import _verify
from .dispatch_store import _execution
from .live_pach import PachError, _encode, _json, _require, _sha


_NAME = "execution.json"
_LIMIT = 16384
# The approved isolation policy for this exercise. A new policy needs explicit review.
_POLICY_SHA256 = "d6e903e9ac56adab8a467122f18a5b95ad3ed2682893c8d512e865cf0a37ea34"


def _body(binding, proof, execution):
    verified, reservation, delivery = _verify(binding, proof)
    try:
        # Reuse the server's closed receipt schema and take a detached copy.
        receipt = _json(_execution(execution, delivery))
    except ValueError as exc:
        raise PachError("Invalid broker execution") from exc
    _require(receipt["policy_sha256"] == _POLICY_SHA256, "Unexpected isolation policy")
    return dict(binding=verified, reservation_id=reservation, delivery_id=delivery,
                execution=receipt)


def _record(body):
    # The checksum detects corruption. Authenticity depends on the private host.
    return _encode(dict(schema=1, sha256=_sha(_encode(body)), **body))


class CompletionJournal:
    """Persist a disposed sandbox's receipt. Recovery cannot claim or execute a task."""

    def __init__(self, case: Path):
        self.case = Path(case)

    @contextmanager
    def _directory(self):
        fd = os.open(self.case, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            _require(info.st_uid == os.getuid() and not info.st_mode & 0o077,
                     "Expected a private recovery directory")
            yield fd
        finally:
            os.close(fd)

    def record(self, binding, proof, execution):
        """Publish a complete file without replacing any prior decision."""
        raw = _record(_body(binding, proof, execution))
        with self._directory() as directory:
            temp = ".execution-" + secrets.token_hex(16)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temp, _NAME, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
            finally:
                os.unlink(temp, dir_fd=directory)
            os.fsync(directory)

    def _read(self, binding, proof):
        try:
            with self._directory() as directory:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(_NAME, flags, dir_fd=directory), "rb") as stream:
                    info = os.fstat(stream.fileno())
                    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                             and not info.st_mode & 0o077, "Expected a private regular record")
                    raw = stream.read(_LIMIT + 1)
        except OSError as exc:
            raise PachError("Missing or unavailable execution record. Hold for review.") from exc
        _require(len(raw) <= _LIMIT, "Oversized execution record")
        body = _body(binding, proof, _json(raw).get("execution"))
        _require(raw == _record(body), "Execution record does not match release")
        return body

    def reconcile(self, manager, binding, proof):
        """Send at most one completion per call. A restart always inspects first."""
        body = self._read(binding, proof)
        verified = body["binding"]
        claimed = dict(state="claimed", reservations=1, deliveries=1, claims=1,
                       receipt=dict(verified, reservation_id=body["reservation_id"]))
        completed = _encode(dict(claimed, state="completed", execution=body["execution"]))
        state = manager("inspect", verified)
        if _encode(state) == _encode(claimed):
            reply = manager("complete", body)
            _require(_encode(reply) == _encode(dict(state="completed", delivery_id=body["delivery_id"])),
                     "Unconfirmed completion. Inspect before retrying.")
            state = manager("inspect", verified)
        _require(_encode(state) == completed, "No matching completion. Hold for review.")
        return state
