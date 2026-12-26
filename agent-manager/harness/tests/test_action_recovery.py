"""B26. Race signed observations against a disposable, in-memory scale target."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock
from uuid import uuid4

from pach_harness import archive, target_audit
from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.stage_gateway import ScalePatch, SimulatedRoute, simulate_scale


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class ActionRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = Path(cls.enterClassContext(TemporaryDirectory()))
        for name in ("ticket", "audit"):
            private, public = cls.keys / name, cls.keys / (name + ".pub")
            subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                            "ec_paramgen_curve:P-256", "-out", private], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public],
                           check=True, capture_output=True)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "ledger.sqlite"
        self.run, self.audit_id = uuid4().hex, str(uuid4())
        self.requester, self.approver, self.writer, self.auditor = people = [
            Principal("shop", "fixture", role) for role in ("requester", "approver", "writer", "auditor")]
        self.roles = {person: person.subject for person in people}
        self.digest = self.approve()
        self.send = Mock(return_value=200)

    def book(self):
        return SimulatedGrants(self.path, "shop", "fixture", self.roles)

    def approve(self):
        book = self.book()
        digest = book.propose(self.requester, self.run, uuid4().hex, Scale())
        book.approve(self.approver, digest)
        return digest

    def deliver(self, digest):
        route = SimulatedRoute(self.send, "stage-01", 0, 0, False)
        return simulate_scale(self.book(), self.writer, digest, Scale(), route=route)

    def sign(self, directory, name, record):
        raw = json.dumps(record).encode()
        (directory / (name + ".json")).write_bytes(raw)
        (directory / (name + ".sig")).write_bytes(archive._openssl(directory, self.keys / name, raw))
        return sha256(raw).hexdigest()

    def evidence(self, code, patch=None):
        if patch is None:
            patch, = self.send.call_args.args
        writer = sha256(self.writer.subject.encode()).hexdigest()
        window = dict(start="2026-12-26T01:00:00Z", end="2026-12-26T02:00:00Z")
        expected = dict(grant=self.digest, attempt=patch.attempt, writer=writer, auditID=self.audit_id)
        ticket = dict(schema=1, revision="b" * 64, request=asdict(Scale()), run=self.run,
                      expected=expected, window=window)
        event = dict(seq=1, auditID=self.audit_id, stage="ResponseComplete",
                     stageTimestamp="2026-12-26T01:30:00Z", verb="patch", requestURI=patch.path,
                     writer=writer, attempt=patch.attempt, body_sha256=sha256(patch.body).hexdigest(),
                     dryRun=False, responseStatus=dict(code=code))
        folder = self.root / uuid4().hex
        folder.mkdir()
        ticket_pin = self.sign(folder, "ticket", ticket)
        audit = dict(schema=1, ticket_sha256=ticket_pin, cluster=patch.cluster, window=window,
                     complete=True, lost=0, count=1, events=[event])
        return dict(directory=folder, ticket_key=self.keys / "ticket.pub", ticket_sha256=ticket_pin,
                    audit_key=self.keys / "audit.pub", audit_sha256=self.sign(folder, "audit", audit))

    def reconcile(self, evidence):
        return target_audit.reconcile(**evidence, grants=self.book(), auditor=self.auditor)

    def test_early_rejection_cannot_authorize_a_second_delivery_before_late_success(self):
        entered, release = Event(), Event()

        def delayed(_):
            entered.set()
            release.wait(timeout=30)
            return 200

        self.send.side_effect = delayed
        with ThreadPoolExecutor(1) as pool:
            writer = pool.submit(self.deliver, self.digest)
            try:
                self.assertTrue(entered.wait(timeout=5))
                rejection = self.evidence(429)
                self.assertEqual(self.reconcile(rejection)["decision"], "hold")
                with self.assertRaises(PermissionError):
                    self.deliver(self.approve())
            finally:
                release.set()
            writer.result(timeout=5)
        self.assertEqual(self.reconcile(rejection)["decision"], "hold")
        self.assertEqual(self.book().inspect(self.auditor, self.digest)["state"], "unknown")
        self.send.assert_called_once()

    def test_rate_limit_invalidates_earlier_approvals_even_if_received_twice(self):
        self.send.return_value = 429
        waiting = self.approve()
        self.deliver(self.digest)
        evidence = self.evidence(429)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.reconcile, [evidence, evidence]))
        self.assertEqual([r["target_effect"] for r in results], ["rejected", "rejected"])
        for digest in (waiting, self.digest):
            with self.assertRaises(PermissionError):
                self.deliver(digest)
        self.send.assert_called_once()
        fresh = self.approve()
        self.assertEqual(self.reconcile(evidence)["target_effect"], "rejected")
        self.assertEqual(self.book().inspect(self.auditor, fresh)["state"], "approved")

    def test_conflicting_signed_outcomes_fence_new_dispatch_after_restart(self):
        self.send.side_effect = TimeoutError
        self.deliver(self.digest)
        rejection, success = self.evidence(409), self.evidence(200)
        self.assertEqual(self.reconcile(rejection)["target_effect"], "rejected")
        self.assertEqual(self.reconcile(success)["decision"], "hold")
        self.assertEqual(self.reconcile(rejection)["decision"], "hold")
        row = self.book().inspect(self.auditor, self.digest)
        self.assertEqual((row["receipt"], row["conflicting_status"]), (409, 200))
        with self.assertRaises(PermissionError):
            self.deliver(self.approve())
        self.send.assert_called_once()

    def test_writer_exit_releases_lock_but_never_replays_an_unsettled_attempt(self):
        script = """
import json, os, sys
from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.stage_gateway import SimulatedRoute, simulate_scale

def stop(patch):
    print(json.dumps([patch.attempt, patch.body.hex()]), flush=True)
    os._exit(37)

writer = Principal('shop', 'fixture', 'writer')
roles = {Principal('shop', 'fixture', name): name for name in ('requester', 'approver', 'writer')}
book = SimulatedGrants(sys.argv[1], 'shop', 'fixture', roles)
simulate_scale(book, writer, sys.argv[2], Scale(), route=SimulatedRoute(stop, 'stage-01', 0, 0, False))
"""
        child = subprocess.run([sys.executable, "-B", "-S", "-c", script, self.path, self.digest],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10)
        self.assertEqual(child.returncode, 37)
        attempt, body = json.loads(child.stdout)
        row = self.book().inspect(self.auditor, self.digest)
        self.assertEqual((row["attempt"], row["reply"], row["state"]), (attempt, None, "unknown"))
        with self.assertRaises(PermissionError):
            self.deliver(self.approve())
        evidence = self.evidence(200, ScalePatch(attempt, bytes.fromhex(body)))
        self.assertEqual(self.reconcile(evidence)["target_effect"], "applied")
        with self.assertRaises(PermissionError):
            self.deliver(self.approve())
        self.send.assert_not_called()

    def test_symlink_lock_never_consumes_approval(self):
        Path(str(self.path) + ".writer").symlink_to(self.path)
        with self.assertRaises(OSError):
            self.deliver(self.digest)
        self.assertEqual(self.book().inspect(self.auditor, self.digest)["state"], "approved")
        self.send.assert_not_called()
