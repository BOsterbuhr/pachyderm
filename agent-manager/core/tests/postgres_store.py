"""Synthetic sidecar for manager-db.sh. Only the disposable Linux Unix socket."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import sys
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness"))
from pach_harness.postgres_store import PostgresStore, StoreError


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
                           port=5432, connect_timeout=5, passfile=str(SHARE / "absent.pgpass"))


class Interrupted(BaseException):
    """Simulate abrupt exit before completion was recorded."""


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
    alpha = PostgresStore("alpha", PROJECT, lambda: session(current))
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
    (SHARE / "verified").touch(exist_ok=False)
    wait("future")
    refused("refused", peer.inspect, first.delivery_id)
    refused("refused", PostgresStore, "alpha", PROJECT, lambda: session("tenant_a"))
    (SHARE / "rejected").touch(exist_ok=False)
    print("manager PostgreSQL adapter verified")


if __name__ == "__main__":
    run()
