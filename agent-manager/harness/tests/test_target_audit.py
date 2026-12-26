"""Disposable keys, redacted response records and a simulated CHG-1842 ledger."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

from pach_harness import archive, target_audit
from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.stage_gateway import SimulatedRoute, simulate_scale


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class TargetAuditTests(unittest.TestCase):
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
        self.prepare()

    def prepare(self, reply=None):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.bundle = self.root / "case"
        self.bundle.mkdir()
        self.requester, self.approver, self.writer, self.auditor = people = [
            Principal("shop", "fixture", role) for role in ("requester", "approver", "writer", "auditor")]
        self.roles = {person: person.subject for person in people}
        book = self.reopen()
        run = uuid4().hex
        self.digest = book.propose(self.requester, run, "original", Scale())
        book.approve(self.approver, self.digest)
        self.send = Mock(return_value=reply, side_effect=TimeoutError if reply is None else None)
        route = SimulatedRoute(self.send, "stage-01", 0, 0, False)
        attempt = simulate_scale(book, self.writer, self.digest, Scale(), route=route)
        request, = self.send.call_args.args
        who = sha256(self.writer.subject.encode()).hexdigest()
        expected = dict(grant=self.digest, attempt=attempt, auditID=str(uuid4()), writer=who)
        window = dict(start="2026-12-26T01:00:00Z", end="2026-12-26T02:00:00Z")
        self.ticket = dict(schema=1, revision="b" * 64, run=run, request=asdict(Scale()),
                           window=window, expected=expected)
        self.event = dict(seq=1, auditID=expected["auditID"], stage="ResponseComplete",
                          stageTimestamp="2026-12-26T01:30:23.543001Z", verb="patch",
                          requestURI=request.path, writer=who, attempt=attempt,
                          body_sha256=sha256(request.body).hexdigest(), dryRun=False,
                          responseStatus=dict(code=200))
        self.audit = dict(schema=1, cluster=request.cluster, window=window.copy(),
                          complete=True, lost=0, count=1, events=[self.event])

    def reopen(self):
        return SimulatedGrants(self.root / "ledger", "shop", "fixture", self.roles, clock=lambda: 1000)

    def row(self):
        return self.reopen().inspect(self.auditor, self.digest)

    def sign(self, name, data, signer):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        (self.bundle / (name + ".json")).write_bytes(raw)
        signature = archive._openssl(self.bundle, self.keys / signer, raw)
        (self.bundle / (name + ".sig")).write_bytes(signature)
        return sha256(raw).hexdigest()

    def export(self, *, signer="audit", ticket_pin=None):
        ticket = self.sign("ticket", self.ticket, "ticket")
        audit = self.sign("audit", dict(self.audit, ticket_sha256=ticket_pin or ticket), signer)
        return dict(ticket_key=self.keys / "ticket.pub", audit_key=self.keys / (signer + ".pub"),
                    ticket_sha256=ticket, audit_sha256=audit)

    def check(self, **overrides):
        return target_audit.reconcile(self.bundle, grants=self.reopen(), auditor=self.auditor,
                                      **(self.export() | overrides))

    def cli(self, keys, status=2):
        args = [str(self.bundle)]
        for key, value in keys.items():
            args.extend(["--" + key.replace("_", "-"), str(value)])
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(target_audit.main(args), status)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("private-marker", out.getvalue())
        report = json.loads(out.getvalue())
        if status == 2:
            self.assertEqual((report["decision"], report["target_effect"]), ("hold", "unknown"))
        return report

    def test_response_reconciles_lost_reply_once_and_never_attests_health(self):
        report = self.cli(self.export(), 0)
        self.assertEqual(self.row()["state"], "unknown")  # CLI is read-only
        self.assertEqual(report, dict(coverage="complete", target_effect="applied",
                                      target_health="unknown", accepted_responses=1,
                                      unmatched_writes=0, response_code=200, decision="reconciled"))
        self.assertEqual(self.check(), report)
        self.assertEqual(self.check(), report)
        row = self.row()
        self.assertEqual((row["state"], row["reply"], row["receipt"], row["ready"]),
                         ("applied", None, 200, 0))
        self.send.assert_called_once()
        self.event["responseStatus"]["code"] = 409
        self.assertEqual(self.check()["coverage"], "conflict")
        self.assertEqual(self.row()["state"], "applied")

    def test_client_reply_cannot_override_independent_evidence(self):
        self.prepare(reply=200)
        self.event["responseStatus"]["code"] = 429
        self.assertEqual(self.check()["coverage"], "conflict")
        self.assertEqual(self.row()["state"], "unknown")
        self.event["responseStatus"]["code"] = 200
        self.assertEqual(self.check()["target_effect"], "applied")
        self.send.assert_called_once()

    def test_rejections_and_ambiguous_responses(self):
        for code in (202, 302, 422, 500):
            with self.subTest(code=code):
                self.event["responseStatus"]["code"] = code
                self.assertEqual(self.check()["decision"], "hold")
                self.assertEqual(self.row()["state"], "unknown")
        for code in (409, 429):
            self.event["responseStatus"]["code"] = code
            self.assertEqual(self.cli(self.export(), 0)["target_effect"], "rejected")
        self.assertEqual(self.check()["target_effect"], "rejected")
        self.assertEqual(self.row()["state"], "rejected")
        self.send.assert_called_once()

    def test_only_explicit_full_read_only_window_establishes_zero(self):
        self.audit.update(count=0, events=[])
        self.assertEqual(self.check()["target_effect"], "unknown")  # missing expected attempt
        self.ticket["expected"] = None
        report = self.cli(self.export(), 0)
        self.assertEqual((report["target_effect"], report["accepted_responses"]), ("no_writes", 0))
        for change in (dict(complete=False), dict(lost=1), dict(count=1)):
            self.audit.update(complete=True, lost=0, count=0)
            self.audit.update(change)
            report = self.cli(self.export())
            self.assertEqual((report["coverage"], report["accepted_responses"]), ("gap", None))
        self.audit.update(count=1, events=[self.event])
        self.assertEqual(self.cli(self.export())["unmatched_writes"], 1)
        self.event["responseStatus"]["code"] = 409
        self.assertEqual(self.cli(self.export())["unmatched_writes"], 0)

    def test_gaps_duplicate_conflicts_and_extras_never_choose_a_match(self):
        self.audit.update(count=2)
        for change, coverage in ((dict(seq=2), "duplicate"),
                                 (dict(seq=2, responseStatus=dict(code=409)), "duplicate"),
                                 (dict(seq=3, auditID=str(uuid4())), "gap"),
                                 (dict(seq=2, auditID=str(uuid4())), "complete")):
            with self.subTest(change=change):
                self.audit.update(events=[self.event, dict(self.event, **change)])
                result = self.check()
                self.assertEqual((result["coverage"], result["decision"]), (coverage, "hold"))
                self.assertEqual(result["unmatched_writes"], 1 if coverage == "complete" else None)
                self.assertEqual(self.row()["state"], "unknown")

    def test_unrelated_or_dry_run_requests(self):
        for change in (dict(verb="update"), dict(requestURI="/other"), dict(auditID=str(uuid4())),
                       dict(writer="a" * 64), dict(attempt=None), dict(attempt=uuid4().hex),
                       dict(body_sha256="f" * 64), dict(dryRun=True)):
            with self.subTest(change=change):
                self.audit["events"] = [dict(self.event, **change)]
                result = self.check()
                self.assertEqual((result["target_effect"], result["unmatched_writes"]),
                                 ("unknown", 0 if change.get("dryRun") else 1))
                self.assertEqual(self.row()["state"], "unknown")

    def test_bad_envelopes_and_event_fields_do_not_escape_into_report(self):
        for change in (dict(stage="RequestReceived"), dict(stageTimestamp=self.ticket["window"]["end"]),
                       dict(stageTimestamp="2026-12-26T01:30:00"), dict(responseStatus=dict(code=True)),
                       dict(requestURI="/other?token=private-marker"), dict(dryRun=0), dict(seq=True),
                       dict(auditID="bad"), dict(requestObject="private-marker")):
            with self.subTest(change=change):
                self.audit["events"] = [dict(self.event, **change)]
                self.assertEqual(self.cli(self.export())["coverage"], "unknown")
        self.audit["events"] = [self.event]
        for key, value in (("window", {}), ("cluster", "foreign"), ("count", True), ("schema", True)):
            old, self.audit[key] = self.audit[key], value
            self.cli(self.export())
            self.audit[key] = old
        self.cli(self.export(ticket_pin="0" * 64))
        self.ticket["request"]["replicas"] = 5.0
        self.cli(self.export())

    def test_pin_signature_key_and_payload_separation(self):
        keys = self.export()
        for kind in ("ticket", "audit"):
            self.cli(keys | {kind + "_sha256": "0" * 64})
            (self.bundle / (kind + ".sig")).write_bytes(b"private-marker")
            self.cli(keys)
            keys = self.export()
        local = self.bundle / "embedded.pub"
        shutil.copy(keys["ticket_key"], local)
        self.cli(keys | dict(ticket_key=local))
        keys = self.export(signer="ticket")
        alias = self.root / "alias.pem"
        alias.write_bytes(b"\n" + keys["ticket_key"].read_bytes())
        self.cli(keys | dict(audit_key=alias))
        keys = self.export()
        keys["audit_sha256"] = self.sign("audit", b'{"schema":1,"schema":1}', "audit")
        self.cli(keys)
        keys = self.export()
        path = self.bundle / "ticket.json"
        path.rename(self.root / "ticket-copy")
        self.cli(keys)
        path.symlink_to(self.root / "ticket-copy")
        self.cli(keys)
        self.assertEqual(self.row()["state"], "unknown")

    def test_ledger_binding_and_auditor_role(self):
        with self.assertRaises(PermissionError):
            target_audit.reconcile(self.bundle, grants=self.reopen(), auditor=self.writer, **self.export())
        run = self.ticket["run"]
        self.ticket["run"] = uuid4().hex
        self.assertEqual(self.check()["coverage"], "conflict")
        self.ticket["run"] = run
        self.event["attempt"] = self.ticket["expected"]["attempt"] = uuid4().hex
        self.assertEqual(self.check()["coverage"], "conflict")
        self.assertEqual(self.row()["state"], "unknown")
