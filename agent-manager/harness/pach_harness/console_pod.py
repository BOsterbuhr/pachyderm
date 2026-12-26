"""Loopback Console relay for the dedicated six-agent pilot pod.

An immutable Secret contains one closed checkpoint, the cluster and user
policies, the server identity and the proxy's public certificate. The
workstation verifies the Kubernetes release at deployment. This container
needs neither a Kubernetes client nor any stored user credentials.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile

from . import archive, native_console
from .view_service import ViewServer


_PROJECT = "pam-tree-59958b9891"
_CLI = Path("/usr/local/bin/pachctl")
_FILES = {"tree.db", "cluster.json", "review.json", "policy.json",
          "proxy.crt", "ca.crt", "tls.crt", "tls.key"}


class _PodServer(ViewServer):
    def __init__(self, port, root, mount, generation):
        self._mount, self._generation = mount, generation
        super().__init__(port, root, tls_dir=generation, identity_policy=root / "policy.json",
                         reviewer_cert=generation / "proxy.crt", console_proxy=True)

    def _observer(self, connection):
        scope = super()._observer(connection)
        # A rotated volume must never keep serving the old policy. Recheck
        # before and after every snapshot, including when grants were unchanged.
        if scope != (_PROJECT, "reviewer") or self._mount.resolve(strict=True) != self._generation:
            raise PermissionError
        return scope

    def _snapshot_feed(self, project):
        return native_console._case_feed(self._runtime, project, host_step=False, client=lambda _: _CLI)


@contextmanager
def _relay(source, scratch, port):
    # Resolve Kubernetes' atomic projection once. Never follow individual
    # file symlinks or mix material from two generations.
    mount = source / "..data"
    generation = mount.resolve(strict=True)
    if generation.parent != source or {p.name for p in generation.iterdir()} != _FILES:
        raise ValueError("Unexpected projection")
    for name in _FILES:
        meta = (generation / name).lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                or meta.st_mode & 0o027 or not 0 < meta.st_size <= 1 << 20):
            raise ValueError("Unsafe projection")

    # Never reuse a previous process's workspace. The TLS key stays on the
    # read-only mount. The private scratch volume belongs only to this relay.
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        root = Path(tmp)
        # fsGroup can set the setgid bit on new emptyDir subdirectories.
        root.chmod(0o700)
        native = root / "native"
        native.mkdir(mode=0o700)
        (root / _PROJECT).mkdir(mode=0o700)
        for name, destination in (
            ("tree.db", root / _PROJECT / "tree.db"),
            ("cluster.json", native / "cluster.json"),
            ("review.json", native / f"{_PROJECT}-review.json"),
            ("policy.json", root / "policy.json"),
        ):
            archive._write(destination, archive._read(generation / name, 1 << 20))
        with _PodServer(port, root, mount, generation) as server:
            yield server


def main():
    os.umask(0o077)
    if os.geteuid() == 0 or len(sys.argv) != 1:
        return 1
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        with _relay(Path("/input"), Path("/tmp"), 18448) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except Exception:
        print("Review unavailable. Check the relay projection and listener.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
