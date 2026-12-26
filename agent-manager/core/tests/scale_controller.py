"""Signed synthetic approval using one private PostgreSQL database and memory route."""
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from uuid import UUID, uuid4

from pach_harness.grants import Principal as Actor, Scale
from pach_harness.native_identity import Principal
from pach_harness.postgres_scale import PostgresScale, ReconciliationRequired
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.postgres_suspension import Outstanding, PostgresSuspension
from pach_harness.run_control import ControlError
from pach_harness.scale_approval import ScaleApproval, ScaleVerifier, canonical_bytes, parse_approval
from pach_harness.stage_gateway import ScalePatch, SimulatedRoute


def exercise(connect):
    with TemporaryDirectory() as tmp:
        def openssl(*args, data=b""):
            return subprocess.run([shutil.which("openssl"), *args], input=data, capture_output=True, cwd=tmp,
                                  env={"HOME": tmp, "OPENSSL_CONF": os.devnull},
                                  check=True, timeout=10).stdout

        openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "key")
        openssl("pkey", "-in", "key", "-pubout", "-out", "key.pub")
        _trial(connect, Path(tmp) / "key.pub", lambda raw: openssl("dgst", "-sha256", "-sign", "key", data=raw))
    print("manager signed scale and lost acknowledgements verified")


def _trial(connect, public, sign):
    check = TestCase()
    manager = Principal("controller", "shop", "scale-main", "manager", "robot:manager")
    peer = replace(manager, project="scale-peer")
    roles = {Actor("shop", "fixture", role): role for role in ("requester", "approver", "writer")}
    requester, reviewer, writer = roles

    def host(user=manager, connection=None):
        store = PostgresStore(user.tenant, user.project, connection or (lambda: connect("tenant_shop")))
        return PostgresScale(PostgresSuspension(store), ScaleVerifier(public, "approver", roles))

    primary, other = host(), host(peer)
    root = primary.tree.open(manager, uuid4(), "a" * 64)
    leaf = primary.tree.open(manager, uuid4(), "b" * 64, parent=root)
    sibling = primary.tree.open(manager, uuid4(), "c" * 64, parent=root)
    foreign = other.tree.open(peer, uuid4(), "d" * 64)

    def fresh(run=leaf, user=manager):
        epoch = host(user).tree.status(user, run).epoch_id
        now = int(time())
        raw = canonical_bytes(ScaleApproval(
            "shop", "fixture", user.project, run.hex, uuid4().hex, epoch.hex, uuid4().hex,
            requester.subject, reviewer.subject, writer.subject, now, now + 180, Scale()))
        return raw, sign(raw)

    sends = []
    route = SimulatedRoute(sends.append, "stage-01", 0, 0, False)
    proof = fresh()
    raw, signature = proof
    changed = canonical_bytes(replace(parse_approval(raw), call_id=uuid4().hex))
    with check.assertRaises(ValueError):
        primary.authorize(manager, changed, signature)
    with check.assertRaises(ControlError):
        primary.authorize(replace(manager, role="observer"), *proof)
    with check.assertRaisesRegex(StoreError, "^denied$"):
        other.authorize(peer, *proof)
    check.assertFalse(primary.tree.store.search("pending"))

    # An ordinary tree grant with all the right fields cannot become an action.
    a = parse_approval(raw)
    generic = primary.tree.authorize(manager, leaf, UUID(a.call_id), sha256(raw).hexdigest(),
                                     UUID(a.approval_id), UUID(a.epoch_id))
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        primary.authorize(manager, *proof)
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        primary.simulate(manager, writer, generic.delivery_id, *proof, Scale(), route=route)
    held = primary.tree.suspend(manager, root)
    primary.tree.resume(manager, root, held.status.hold_id)

    # A substitution revokes the original even for a restarted manager.
    proof = fresh()
    first = primary.authorize(manager, *proof)
    check.assertEqual(host().authorize(manager, *proof), first)
    with check.assertRaisesRegex(StoreError, "^denied$"):
        primary.simulate(manager, writer, first.delivery_id, *proof, Scale(cluster="prod-01"), route=route)
    check.assertEqual(host().tree.store.inspect(first.delivery_id).state, "revoked")
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        host().simulate(manager, writer, first.delivery_id, *proof, Scale(), route=route)
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        host().authorize(manager, *proof)

    # A genuinely new approval is still subject to role withdrawal and suspension.
    proof, waiting = fresh(), fresh()
    delivery = primary.authorize(manager, *proof).delivery_id
    for actor in (requester, reviewer, writer):
        role = roles.pop(actor)
        with check.assertRaises(ValueError):
            primary.simulate(manager, writer, delivery, *proof, Scale(), route=route)
        roles[actor] = role
    with check.assertRaisesRegex(StoreError, "^denied$"):
        primary.simulate(manager, reviewer, delivery, *proof, Scale(), route=route)
    with check.assertRaises(PermissionError):
        primary.simulate(manager, writer, delivery, *proof, Scale(), route=replace(route, mesh_retries=1))
    check.assertEqual(primary.tree.store.inspect(delivery).state, "queued")
    held = primary.tree.suspend(manager, root)
    host().tree.resume(manager, root, held.status.hold_id)
    for stale in (proof, waiting):
        with check.assertRaisesRegex(StoreError, "^conflict$"):
            host().authorize(manager, *stale)
    check.assertFalse(sends)

    # Prove an independent controller saw the committed begin before contact.
    # Collect observations outside the callback, where assertion errors would
    # intentionally be treated as lost replies by the dispatch protocol.
    proof = fresh()
    delivery = primary.authorize(manager, *proof).delivery_id
    observations = []

    def lost(patch):
        sends.append(patch)
        remote = host().tree
        observations.append(remote.store.inspect(delivery).state)
        observations.append(remote.suspend(manager, root))
        with remote.store._transaction() as cur:
            cur.execute("SELECT clock_timestamp()")
            observations.append(cur.fetchone()[0])
        raise TimeoutError

    # Drop only the sender's first commit acknowledgement after the callback.
    # The real commit returns before the synthetic disconnect is raised.
    dropped = []

    class Connection:
        def __init__(self):
            self.connection = connect("tenant_shop")

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            self.connection.commit()
            if sends and not dropped:
                dropped.append(delivery)
                raise ConnectionError("synthetic commit acknowledgement loss")

    sender = host(connection=Connection)
    with check.assertRaises(ReconciliationRequired) as lost_commit:
        sender.simulate(manager, writer, delivery, *proof, Scale(), route=replace(route, send_once=lost))
    check.assertEqual(lost_commit.exception.delivery_id, delivery)
    check.assertEqual(dropped, [delivery])
    result = host().tree.store.inspect(delivery)
    check.assertEqual((result.state, result.receipt_sha256), ("unknown", None))
    check.assertEqual(sends, [ScalePatch(delivery.hex, (
        b'[{"op":"test","path":"/metadata/uid","value":"U1"},'
        b'{"op":"test","path":"/metadata/resourceVersion","value":"R1"},'
        b'{"op":"test","path":"/spec/replicas","value":3},'
        b'{"op":"replace","path":"/spec/replicas","value":5}]'))])
    check.assertEqual(observations[0], "in_flight")
    hold = observations[1]
    check.assertEqual(hold.outstanding, (Outstanding(leaf, delivery, "in_flight"),))
    resumed = host().tree.resume(manager, root, hold.status.hold_id)
    check.assertEqual(resumed.outstanding, (Outstanding(leaf, delivery, "unknown"),))

    # Even freshly signed replacements in a different project are blocked.
    for user, run in ((manager, leaf), (manager, sibling), (peer, foreign)):
        with check.assertRaisesRegex(StoreError, "^conflict$"):
            host(user).authorize(user, *fresh(run, user))
    with check.assertRaises(ReconciliationRequired) as caught:
        host().simulate(manager, writer, delivery, *proof, Scale(), route=route)
    check.assertEqual(caught.exception.delivery_id, delivery)
    check.assertEqual(host().tree.store.search("held"), [result])
    check.assertFalse(host().tree.store.search("pending"))
    check.assertFalse(other.tree.store.search("pending"))
    check.assertFalse(other.tree.store.search("held"))
    check.assertEqual(len(sends), 1)

    from scale_settlement import exercise as review
    review(connect, host, manager, peer, delivery, proof, public, sends[0], observations[2])
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        host(peer).authorize(peer, *fresh(foreign, peer))
    check.assertEqual(len(sends), 1)
