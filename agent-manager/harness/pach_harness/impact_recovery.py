"""Host-pinned, offline withdrawal state for one fixed ImpactIndex inventory."""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from .archive import _DIGEST, _encode, _json, _read
from .impact import ImpactIndex


_LIMIT = 1 << 20


class PersistentImpactIndex(ImpactIndex):
    """The host supplies a current checkpoint, or explicitly creates a new ledger with None.

    Keep the checkpoint and path private. Expose only lookup and withdraw to callers.
    A stale process must reopen at the separately retained checkpoint.
    """

    def __init__(self, admissions, *, authenticate, policy_path, ledger_path, checkpoint):
        if checkpoint is not None and (type(checkpoint) is not str or not _DIGEST.fullmatch(checkpoint)):
            raise ValueError("Invalid impact checkpoint")
        self._ledger = Path(ledger_path).absolute()
        self._checkpoint = checkpoint
        super().__init__(admissions, authenticate=authenticate, policy_path=policy_path)

    @property
    def checkpoint(self):
        """Host-only digest to retain separately after creation and every successful withdrawal."""
        return self._checkpoint

    @contextmanager
    def _lock(self):
        # Lock the directory so atomic file replacement cannot strand a waiting writer.
        fd = os.open(self._ledger.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            meta = os.fstat(fd)
            if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) != 0o700:
                raise PermissionError("Expected private impact directory")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)

    def _bytes(self):
        return _encode(dict(schema=1, inventory=self._binding, withdrawn=sorted(self._withdrawn)))

    def _persist(self, fd):
        raw = self._bytes()
        if len(raw) > _LIMIT:
            raise ValueError("Withdrawal inventory too large")
        with NamedTemporaryFile(dir=self._ledger.parent, delete=False) as temp:
            path = Path(temp.name)
            try:
                temp.write(raw)
                temp.flush()
                os.fsync(temp.fileno())
                if self._checkpoint is None:
                    # Exclusive initialization must never clear an existing withdrawal.
                    os.link(path, self._ledger)
                else:
                    os.replace(path, self._ledger)
            finally:
                path.unlink(missing_ok=True)
        os.fsync(fd)
        self._checkpoint = sha256(raw).hexdigest()

    def _read_state(self):
        meta = self._ledger.lstat()
        if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) != 0o600:
            raise PermissionError("Expected private impact ledger")
        raw = _read(self._ledger, _LIMIT)
        if sha256(raw).hexdigest() != self._checkpoint:
            raise ValueError("Stale impact checkpoint")
        return raw

    def _inventory_pin(self):
        pins = sorted((case.tenant, case.project, case.owner, case.snapshot_sha256,
                       sha256(_read(Path(case.trusted_key), 16384)).hexdigest())
                      for case in self._inventory)
        return sha256(_encode(pins)).hexdigest()

    def rebuild(self):
        """Verify archive bytes and routes from scratch, retaining only admitted markers."""
        try:
            binding = self._inventory_pin()
            super().rebuild()
            if self._inventory_pin() != binding:
                raise ValueError("Changed impact inventory")
            self._binding = binding
            with self._lock() as fd:
                if self._checkpoint is None:
                    self._persist(fd)
                    return
                raw = self._read_state()
                self._withdrawn = {tuple(row) for row in _json(raw)["withdrawn"]}
                available = self._db.execute(
                    "SELECT tenant, project, repo_type, repo, revision, path FROM hits")
                if self._bytes() != raw or not self._withdrawn.issubset(available):
                    raise ValueError("Changed impact inventory")
        except Exception:
            self.close()
            raise

    def _report(self, credential, revision, role):
        if self._db is None:
            raise RuntimeError("Impact index unavailable")
        with self._lock() as fd:
            self._read_state()
            if self._inventory_pin() != self._binding:
                raise ValueError("Changed impact inventory")
            count = len(self._withdrawn)
            # Authenticate against the live host mapping after acquiring the lock.
            report = super()._report(credential, revision, role)
            if len(self._withdrawn) != count:
                try:
                    self._persist(fd)
                except Exception:
                    self.close()
                    raise
            return report
