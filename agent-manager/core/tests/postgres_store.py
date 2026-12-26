"""Synthetic sidecar for manager-db.sh. Only the disposable Linux Unix socket."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory
import json
import os
from pathlib import Path
import stat
import sys
from threading import Barrier
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness"))
from pach_harness.postgres_store import PostgresStore, StoreError
from dispatch_postgres import dispatch_trial


SHARE = Path("/tmp/pam-b06-share")
PROJECT = "pam-python"
DIGEST, PAYLOAD, RECEIPT = ("a" * 64, "b" * 64, "c" * 64)


def require(value):
    if not value:
        raise RuntimeError("invalid PostgreSQL exercise")


def wait(name):
    deadline = monotonic() + 90
    while not (SHARE / name).is_file():
        require(monotonic() < deadline)
        sleep(0.2)


def refused(code, fn, *args):
    try:
        fn(*args)
    except StoreError as error:
        require(str(error) == code)
    else:
        raise RuntimeError("expected refusal")


def session(login):
    return psycopg.connect(dbname="pam_manager", host=str(SHARE), user=login,
                           port=5432, connect_timeout=5, passfile=str(SHARE / "absent.pgpass"),
                           options="-c synchronous_commit=off")


class Interrupted(BaseException):
    """Simulate abrupt exit before completion was recorded."""


def bridge_trial():
    # Import only the offline transport fixtures. No binary or cluster calls.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness/tests"))
    from test_registration_bridge import Fixture, PROJECT as project
    from pach_harness.live_pach import PachError, _sha

    def store():
        return PostgresStore("synthetic", project, lambda: session("tenant_synthetic"))

    with TemporaryDirectory() as root, closing(Fixture(Path(root) / "case", store())) as fx:
        def command(*args, **kw):
            if args[:2] == ("put", "file"):
                digest = _sha((fx.case / "binding.json").read_bytes())
                with session("tenant_synthetic") as db:
                    row = db.execute("""SELECT request_sha256 FROM pam.runs
                                        WHERE project=%s AND request_id=%s::uuid""",
                                     (project, fx.pach.dispatch["dispatch_id"])).fetchone()
                require(row == (digest,) and not store().search("pending"))
            return fx.cluster(*args, **kw)

        fx.pach._cmd = command
        fx.bridge.submit(fx.pach)
        fx.register()
        fx.bridge.verify(fx.pach)
        run = UUID(json.loads((fx.case / "pin.json").read_bytes())["run_id"])
        request = UUID(fx.pach.dispatch["dispatch_id"])
        digest = _sha((fx.case / "binding.json").read_bytes())
        for wrong in ((uuid4(), request, digest), (run, uuid4(), digest), (run, request, PAYLOAD)):
            refused("denied", store().enqueue_existing, *wrong, uuid4(), PAYLOAD)
        with session("tenant_synthetic") as db:
            require(db.execute("SELECT run_id FROM pam.runs WHERE project=%s", (project,)).fetchall()
                    == [(run,)])
        require(not store().search("pending"))
        fx.restart(store())
        delivery = fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        require(delivery.state == "confirmed" and delivery.fence == 1)
        require(delivery.payload_sha256 == _sha((fx.case / "release.json").read_bytes()))
        require(delivery.receipt_sha256 == _sha((fx.case / "execution.json").read_bytes()))
        fx.restart(store())
        require(fx.bridge.status() == "confirmed")
        try:
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        except PachError:
            pass
        else:
            raise RuntimeError("duplicate bridge execution")
        require(fx.shell.run.call_count == 1 and fx.cluster.commands.count(("put", "file")) == 1)

    with TemporaryDirectory() as root, closing(Fixture(Path(root) / "failed", store())) as fx:
        def ambiguous(*args, **kw):
            if args[:2] in (("put", "file"), ("get", "file")):
                raise PachError("unconfirmed packet")
            return fx.cluster(*args, **kw)
        fx.cluster.count = 1
        fx.pach._cmd = ambiguous
        try:
            fx.bridge.submit(fx.pach)
        except PachError:
            pass
        else:
            raise RuntimeError("accepted an unverified packet")
        fx.restart(store())
        require((fx.case / "pin.json").is_file() and fx.bridge.status() == "upload_hold")
        require(not store().search("pending") and not fx.shell.run.called)
    print("registration bridge verified")


def local_checks(label, *modules):
    """Run both offline ledgers from the same committed archive as the SQL trial."""
    import unittest

    tests = Path(__file__).resolve().parents[2] / "harness" / "tests"
    suite = unittest.TestSuite()
    for name in modules:
        group = unittest.TestLoader().discover(str(tests), pattern=name + ".py")
        require(group.countTestCases() > 0)
        suite.addTest(group)
    result = unittest.TextTestRunner(verbosity=0).run(suite)
    require(result.wasSuccessful() and not result.skipped and not result.expectedFailures)
    print(f"manager local {label} checks verified ({result.testsRun})")


def run():
    require(len(sys.argv) == 1 and os.geteuid() != 0)
    info = SHARE.lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.geteuid())
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    wait("ready")
    require((SHARE / ".s.PGSQL.5432").is_socket())
    # Two authenticated logins, same project and logical keys. Driver sessions
    # are short-lived so all recovery reads use independent transactions.
    current = "tenant_a"
    # Deliberately return asynchronous connections, including after restart.
    with session(current) as db:
        require(db.execute("SHOW synchronous_commit").fetchone() == ("off",))
    alpha = PostgresStore("alpha", PROJECT, lambda: session(current))
    with alpha._transaction() as cur:
        cur.execute("SHOW synchronous_commit")
        require(cur.fetchone() == ("on",))
    beta = PostgresStore("beta", PROJECT, lambda: session("tenant_b"))
    peer = PostgresStore("alpha", PROJECT, lambda: session("tenant_a"))
    args = (uuid4(), DIGEST, uuid4(), PAYLOAD)
    first = alpha.enqueue(*args)
    other = beta.enqueue(*args)
    require(other.delivery_id != first.delivery_id and first == peer.enqueue(*args))
    refused("conflict", alpha.enqueue, *args[:3], RECEIPT)
    require(alpha.search("pending") == [first] and beta.search("pending") == [other])
    require(alpha.search("pending", after=first.delivery_id) == [])
    foreign = PostgresStore("alpha", "pam-other", lambda: session("tenant_a"))
    for reader in (foreign, beta):
        refused("denied", reader.inspect, first.delivery_id)
        refused("denied", reader.dispatch, first.delivery_id, uuid4(), lambda item: RECEIPT)
    current = "tenant_b"
    refused("denied", alpha.inspect, other.delivery_id)
    current = "tenant_a"

    # A competing manager must see the committed in-flight state while the
    # callback runs. A race may lose on the fence or on serialization.
    barrier = Barrier(2)
    observed = []

    def attempt(item):
        observed.append(peer.inspect(item.delivery_id))
        return RECEIPT

    def compete(store):
        barrier.wait(timeout=5)
        try:
            return store.dispatch(first.delivery_id, uuid4(), attempt).state
        except StoreError as error:
            return str(error)

    with ThreadPoolExecutor(2) as workers:
        require(sorted(workers.map(compete, (alpha, peer))) == ["confirmed", "conflict"])
    require([r.state for r in observed] == ["in_flight"])
    require(peer.inspect(first.delivery_id).receipt_sha256 == RECEIPT)
    refused("conflict", peer.dispatch, first.delivery_id, uuid4(), attempt)
    require(len(observed) == 1)

    def lost(item):
        raise TimeoutError

    def crash(item):
        raise Interrupted

    uncertain = alpha.enqueue(*args[:2], uuid4(), PAYLOAD)
    require(alpha.dispatch(uncertain.delivery_id, uuid4(), lost).state == "unknown")
    abandoned = alpha.enqueue(*args[:2], uuid4(), PAYLOAD)
    try:
        alpha.dispatch(abandoned.delivery_id, uuid4(), crash)
    except Interrupted:
        pass
    require({r.state for r in peer.search("held")} == {"in_flight", "unknown"})
    require(not peer.search("pending"))
    for item in (uncertain, abandoned):
        refused("conflict", peer.dispatch, item.delivery_id, uuid4(), attempt)
    require(len(observed) == 1)
    bridge_trial()
    dispatch_trial(session)
    from import_dispatch import exercise as import_trial
    import_trial(session)
    from control_postgres import exercise as control_trial
    control_trial(session)
    from suspension_adapter import exercise as adapter_trial
    from suspension_races import run as suspension_trial
    from suspension_crash import exercise as crash_trial
    from suspension_snapshot import exercise as snapshot_trial
    adapter_trial(session)
    snapshot_trial(session)
    crash_trial(session)
    suspension_trial(session, PostgresStore("alpha", "pam-suspend", lambda: session("tenant_a")))
    from scale_races import exercise as race_scale
    from scale_controller import exercise as signed_scale
    race_scale(session)
    signed_scale(session)
    (SHARE / "verified").touch(exist_ok=False)
    wait("future")
    refused("refused", peer.inspect, first.delivery_id)
    refused("refused", PostgresStore, "alpha", PROJECT, lambda: session("tenant_a"))
    (SHARE / "rejected").touch(exist_ok=False)
    print("manager PostgreSQL adapter verified")
    local_checks("suspension", "test_grant_suspension", "test_suspended_gateway", "test_postgres_suspension")
    local_checks("scale", "test_scale_approval", "test_postgres_scale", "test_scale_uncertainty")
    local_checks("settlement", "test_scale_evidence", "test_postgres_settlement")


if __name__ == "__main__":
    run()
