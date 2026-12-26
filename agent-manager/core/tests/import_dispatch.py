"""SQLite import rehearsal on manager-db.sh's isolated private socket only."""
from contextlib import closing
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from pach_harness.dispatch_import import DispatchImportError, migrate_dispatch
from pach_harness.dispatch_store import DispatchStore
from pach_harness.postgres_dispatch import PostgresDispatchStore
from pach_harness.postgres_store import PostgresStore


def _check(ok):
    if not ok:
        raise AssertionError("dispatch import rehearsal failed")


def _refuse(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except (ValueError, DispatchImportError):
        return
    raise AssertionError("expected dispatch import refusal")


def exercise(session):
    tenant, project, ledger = "alpha", "pam-import", uuid4().hex
    db = PostgresStore(tenant, project, lambda: session("tenant_a"))
    scope = dict(tenant=tenant, project=project)
    rows = []
    with TemporaryDirectory() as folder:
        path = Path(folder).resolve() / "dispatch.db"
        with closing(DispatchStore(path, ledger_id=ledger, initialize=True)) as source:
            for stage in range(5):
                b = dict(scope, schema=1, dispatch_id=uuid4().hex, attempt_id=uuid4().hex,
                         input_commit=uuid4().hex, spec_commit=uuid4().hex, packet_sha256="a" * 64)
                source.bind(b)
                receipt = source.register(b) if stage >= 1 else None
                did = source.release(b, receipt)["delivery_id"] if stage >= 2 else None
                if stage >= 3:
                    source.claim(b, receipt["reservation_id"], did)
                if stage == 4:
                    source.complete(b, receipt["reservation_id"], did,
                                    dict(delivery_id=did, sandbox_id="sandbox-import", deleted=True,
                                         policy_sha256="f" * 64, result=dict(decision="HOLD", shortfall_m=100)))
                rows.append((b, source.inspect(b), did))
        path.chmod(0o400)
        before = path.read_bytes()
        args = dict(scope, ledger_id=ledger, sha256=hashlib.sha256(before).hexdigest())
        connect = lambda: session("import_owner")
        _refuse(migrate_dispatch, path, **args, connect=lambda: session("tenant_a"))
        _refuse(PostgresDispatchStore, db, ledger)
        _check(migrate_dispatch(path, **args, connect=connect) == dict(dispatches=5, events=15, held=1))
        _refuse(migrate_dispatch, path, **args, connect=connect)
        _refuse(PostgresDispatchStore, db, ledger, initialize=True)
        _check(path.read_bytes() == before and list(path.parent.iterdir()) == [path])

    old = PostgresDispatchStore(db, ledger)
    with closing(old), closing(PostgresDispatchStore(db, ledger)) as current:
        _refuse(old.register, rows[0][0])
        for index, (b, status, did) in enumerate(rows):
            _check(current.inspect(b) == status)
            if did:
                _check(current.release(b, status["receipt"])["delivery_id"] == did)
                _check(db.inspect(UUID(did)).state == ("queued", "in_flight", "confirmed")[index - 2])
            if index >= 3:
                _check(current.claim(b, status["receipt"]["reservation_id"], did)["claimed"] is False)
        _check([d.delivery_id.hex for d in db.search("pending")] == [rows[2][2]])
        _check([d.delivery_id.hex for d in db.search("held")] == [rows[3][2]])
        b, status, did = rows[4]
        current.complete(b, status["receipt"]["reservation_id"], did, status["execution"])
    print("manager dispatch import verified")
