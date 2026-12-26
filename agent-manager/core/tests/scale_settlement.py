"""Offline B26 exercise using disposable evidence keys and a separate auditor login."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from psycopg.errors import SerializationFailure

from pach_harness.postgres_scale import ReconciliationRequired
from pach_harness.postgres_settlement import (
    ScaleAuditor, ScaleOutcome, _OBSERVE, _arguments, read_outcome, review_current,
)
from pach_harness.postgres_store import StoreError
from pach_harness.scale_approval import parse_approval
from pach_harness.scale_evidence import verified_scale_evidence
from settlement_races import exercise as exercise_races


def _timestamp(t):
    return t.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def exercise(connect, host, manager, peer, delivery, proof, public, patch, response_time):
    check = TestCase()
    reader = replace(manager, subject="reader", role="observer", principal="user:review")
    store = host().tree.store
    original = store.inspect(delivery)
    check.assertEqual(original.state, "unknown")
    check.assertEqual(read_outcome(store, reader, delivery), ScaleOutcome("unknown"))
    with check.assertRaisesRegex(StoreError, "^denied$"):
        read_outcome(host(peer).tree.store, peer, delivery)
    with check.assertRaisesRegex(StoreError, "^denied$"):
        read_outcome(store, peer, delivery)

    def history():
        with store._transaction() as cur:
            cur.execute("""SELECT state, recorded_at FROM pam.events
                           WHERE delivery_id=%s::uuid ORDER BY seq""", (delivery,))
            return cur.fetchall()

    before = history()
    check.assertEqual([row[0] for row in before], ["queued", "leased", "in_flight", "unknown"])
    start, finish = before[2][1], before[3][1]
    check.assertLessEqual(start, response_time)
    check.assertLess(response_time, finish)
    raw, signature = proof
    approval = parse_approval(raw)
    audit_id = uuid4()
    window = {"start": _timestamp(start - timedelta(seconds=1)), "end": _timestamp(finish)}
    writer = sha256(approval.writer.encode()).hexdigest()
    expected = dict(grant=sha256(raw).hexdigest(), attempt=patch.attempt,
                    writer=writer, auditID=str(audit_id))
    ticket = dict(schema=1, revision=original.request_sha256, run=approval.run_id,
                  request=asdict(approval.request), window=window, expected=expected)
    event = dict(seq=1, auditID=str(audit_id), stage="ResponseComplete",
                 stageTimestamp=_timestamp(response_time), verb="patch", requestURI=patch.path,
                 writer=writer, attempt=patch.attempt, body_sha256=sha256(patch.body).hexdigest(),
                 dryRun=False, responseStatus=dict(code=200))

    with TemporaryDirectory() as temp:
        root = Path(temp)

        def openssl(*args, data=b""):
            return subprocess.run([shutil.which("openssl"), *args], input=data, capture_output=True,
                                  cwd=root, env={"HOME": temp, "OPENSSL_CONF": os.devnull},
                                  check=True, timeout=10).stdout

        for name in ("ticket", "audit"):
            openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", name)
            openssl("pkey", "-in", name, "-pubout", "-out", name + ".pub")
        keys = dict(approver_key=public, ticket_key=root / "ticket.pub", audit_key=root / "audit.pub")

        def sign(bundle, name, payload):
            data = json.dumps(payload, sort_keys=True).encode()
            (bundle / (name + ".json")).write_bytes(data)
            sig = openssl("dgst", "-sha256", "-sign", name, data=data)
            (bundle / (name + ".sig")).write_bytes(sig)
            return sha256(data).hexdigest()

        def export(label, code, *, source=ticket, complete=True):
            bundle = root / label
            bundle.mkdir()
            ticket_pin = sign(bundle, "ticket", source)
            audit = dict(schema=1, ticket_sha256=ticket_pin, cluster=patch.cluster, window=window,
                         count=1, complete=complete, lost=0,
                         events=[dict(event, responseStatus=dict(code=code))])
            audit_pin = sign(bundle, "audit", audit)
            return dict(directory=bundle, approval=raw, approval_signature=signature,
                        ticket_sha256=ticket_pin, audit_sha256=audit_pin)

        def reviewer(connection=lambda: connect("shop_auditor")):
            return ScaleAuditor(manager.project, connection, **keys)

        first = export("success", 200)
        evidence = verified_scale_evidence(**first, **keys)
        exercise_races(connect, _arguments(evidence))
        with check.assertRaises(ValueError):
            reviewer().observe(delivery, **export("missing", 200, complete=False))
        with check.assertRaisesRegex(StoreError, "^refused$"):
            reviewer().observe(delivery, **export("foreign", 200, source=dict(ticket, revision="e" * 64)))
        with check.assertRaisesRegex(StoreError, "^unsafe_session$"):
            reviewer(lambda: connect("tenant_shop")).observe(delivery, **first)
        with check.assertRaisesRegex(StoreError, "^denied$"):
            reviewer().observe(uuid4(), **first)
        check.assertEqual(read_outcome(store, reader, delivery), ScaleOutcome("unknown"))

        class Disconnect:
            def __init__(self):
                self.inner = connect("shop_auditor")

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def commit(self):
                self.inner.commit()
                raise ConnectionError("synthetic audit acknowledgement loss")

        # Even an exact replay from a stale snapshot must serialize with the commit.
        with closing(connect("shop_auditor")) as stale, stale.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("SET LOCAL statement_timeout='10s'")
            cur.execute("SELECT txid_current_snapshot()")
            cur.fetchone()
            with check.assertRaises(ReconciliationRequired) as lost:
                reviewer(Disconnect).observe(delivery, **first)
            with check.assertRaises(SerializationFailure):
                cur.execute(_OBSERVE, _arguments(evidence))
            stale.rollback()
        check.assertEqual(lost.exception.delivery_id, delivery)
        settled = ScaleOutcome("applied", 200, first["ticket_sha256"], first["audit_sha256"], audit_id)
        check.assertEqual(read_outcome(host().tree.store, reader, delivery), settled)
        check.assertEqual(reviewer().observe(delivery, **first), "applied")
        check.assertEqual(read_outcome(store, reader, delivery), settled)

        def current(bundle):
            return review_current(store, reader, delivery, **keys, **bundle)

        check.assertEqual(current(first), settled)
        check.assertEqual(current(export("new-gap", 200, complete=False)), ScaleOutcome("unknown"))
        changed = export("changed", 409)
        check.assertEqual(current(changed), ScaleOutcome("unknown"))
        check.assertEqual(read_outcome(store, reader, delivery), settled)

        # The original record survives, but it can no longer be presented as
        # decisive once another valid signed window disagrees.
        for bundle in (changed, first, export("limited", 429), first):
            check.assertEqual(reviewer().observe(delivery, **bundle), "conflict")
            check.assertEqual(read_outcome(host().tree.store, reader, delivery), ScaleOutcome("conflict"))

        check.assertEqual(current(first), ScaleOutcome("conflict"))

    check.assertEqual(store.inspect(delivery), original)
    check.assertEqual(history(), before)
    check.assertEqual(store.search("held"), [original])
    check.assertFalse(store.search("pending"))
    print("manager signed settlement and persistent conflict verified")
