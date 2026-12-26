"""Explicit PostgreSQL selection for the private, single-scope dispatch pod."""
import hashlib
import os
from pathlib import Path
import re


def dispatch_store(env, principals, *, ledger_id, initialize):
    from .dispatch_server import _LABEL, _matches

    tenant, project = env.get("PAM_TENANT"), env.get("PAM_PROJECT")
    user = env.get("PAM_PG_USER")
    if (not _matches(_LABEL, tenant) or not _matches(_LABEL, project)
            or not isinstance(user, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", user)
            or env.get("PAM_PG_SOCKET") != "/socket" or not principals
            or any(pair[1:] != (tenant, project) for pair in principals.values())
            or any(k.startswith("PG") for k in os.environ)):
        raise ValueError("Expected one pinned PostgreSQL dispatch scope and private socket")
    from .postgres_dispatch import PostgresDispatchStore
    from .postgres_store import PostgresStore
    import psycopg

    def connect():
        return psycopg.connect(dbname="pam_manager", user=user, host="/socket", port=5432,
                               passfile="/socket/absent.pgpass", connect_timeout=3,
                               options="-c statement_timeout=3500 -c lock_timeout=2000")

    return PostgresDispatchStore(PostgresStore(tenant, project, connect), ledger_id,
                                 initialize=initialize)


# Trusted operator-side helper. No database credentials or download at pod startup.
_WHEELS = {
    "psycopg-3.3.11-py3-none-any.whl":
        "df7bcaeacddfe33dd05bf8d83b1ea575af3a1f79346f6a675f5f78d32eccc94e",
    "psycopg_binary-3.3.11-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl":
        "b7ebe361ab11e0fcdca112ff91cb8171fb38da7453f83c930e3605d6bab1936a",
    "typing_extensions-4.16.0-py3-none-any.whl":
        "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8",
}

_INSTALL = """
import hashlib, io, pathlib, sys, zipfile
target = pathlib.Path('/driver')
for digest in sys.argv[1:]:
    size = int.from_bytes(sys.stdin.buffer.read(4), 'big')
    if not 0 < size < 8_000_000:
        raise ValueError('invalid wheel size')
    data = sys.stdin.buffer.read(size)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('wheel mismatch')
    with zipfile.ZipFile(io.BytesIO(data)) as wheel:
        wheel.extractall(target)
if sys.stdin.buffer.read(1):
    raise ValueError('unexpected input')
sys.path.insert(0, str(target))
import psycopg
if psycopg.pq.__impl__ != 'binary' or psycopg.__version__ != '3.3.11':
    raise ValueError('driver mismatch')
(target / 'ready').touch(exist_ok=False)
"""


def driver_payload(root):
    payload = bytearray()
    for filename, expected in _WHEELS.items():
        source = Path(root) / "pydb" / filename
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 8_000_000:
            raise ValueError("Expected a private driver wheel")
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Unexpected PostgreSQL driver digest")
        payload.extend(len(data).to_bytes(4, "big"))
        payload.extend(data)
    return bytes(payload)


def deliver_driver(cluster, root):
    cluster.call("exec", "-i", "pod/" + cluster.project, "-c", "dispatch", "--",
                 "python3", "-I", "-B", "-S", "-c", _INSTALL, *_WHEELS.values(),
                 data=driver_payload(root))
