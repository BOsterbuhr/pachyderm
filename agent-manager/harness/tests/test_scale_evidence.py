"""Historical CHG-1842 evidence with synthetic records and disposable keys."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from pach_harness import archive
from pach_harness.grants import Scale
from pach_harness.scale_approval import ScaleApproval, canonical_bytes
from pach_harness.scale_evidence import ScaleEvidence, verified_scale_evidence


class ScaleEvidenceTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = Path(cls.enterClassContext(TemporaryDirectory()))
        for name in ("approver", "ticket", "audit"):
            cls.openssl("genpkey", "-algorithm", "EC", "-pkeyopt",
                        "ec_paramgen_curve:P-256", "-out", name)
            cls.openssl("pkey", "-in", name, "-pubout", "-out", name + ".pub")

    @classmethod
    def openssl(cls, *args):
        return subprocess.run([shutil.which("openssl"), *args], cwd=cls.keys,
                              env={"HOME": str(cls.keys), "OPENSSL_CONF": os.devnull},
                              capture_output=True, check=True, timeout=10).stdout

    def setUp(self):
        self.case = Path(self.enterContext(TemporaryDirectory()))
        self.approval = ScaleApproval(
            "shop", "fixture", "review", uuid4().hex, uuid4().hex, uuid4().hex, uuid4().hex,
            "requester", "reviewer", "gateway", 1000, 1300, Scale())
        self.raw = canonical_bytes(self.approval)
        self.signature = archive._openssl(self.case, self.keys / "approver", self.raw)
        self.delivery, self.event_id = uuid4(), uuid4()
        writer = sha256(b"gateway").hexdigest()
        expected = dict(grant=sha256(self.raw).hexdigest(), attempt=self.delivery.hex,
                        writer=writer, auditID=str(self.event_id))
        window = dict(start="1970-01-01T00:16:39Z", end="1970-01-01T00:21:41Z")
        self.ticket = dict(schema=1, revision="b" * 64, run=self.approval.run_id,
                           request=asdict(Scale()), window=window, expected=expected)
        patch = (b'[{"op":"test","path":"/metadata/uid","value":"U1"},'
                 b'{"op":"test","path":"/metadata/resourceVersion","value":"R1"},'
                 b'{"op":"test","path":"/spec/replicas","value":3},'
                 b'{"op":"replace","path":"/spec/replicas","value":5}]')
        self.event = dict(seq=1, auditID=str(self.event_id), stage="ResponseComplete",
                          stageTimestamp="1970-01-01T00:17:00.123456Z", verb="patch",
                          requestURI="/apis/apps/v1/namespaces/shop/deployments/cart/scale",
                          writer=writer, attempt=self.delivery.hex, body_sha256=sha256(patch).hexdigest(),
                          dryRun=False, responseStatus=dict(code=200))
        self.audit = dict(schema=1, cluster="stage-01", window=window.copy(),
                          complete=True, lost=0, count=1, events=[self.event])

    def sign(self, name, data, key):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        (self.case / (name + ".json")).write_bytes(raw)
        signature = archive._openssl(self.case, self.keys / key, raw)
        (self.case / (name + ".sig")).write_bytes(signature)
        return sha256(raw).hexdigest()

    def export(self, *, ticket=None, audit=None, issuer="ticket", collector="audit"):
        ticket_pin = self.sign("ticket", self.ticket if ticket is None else ticket, issuer)
        audit_pin = self.sign("audit", dict(ticket_sha256=ticket_pin) |
                              (self.audit if audit is None else audit), collector)
        return dict(approval=self.raw, approval_signature=self.signature,
                    approver_key=self.keys / "approver.pub", ticket_key=self.keys / (issuer + ".pub"),
                    audit_key=self.keys / (collector + ".pub"), ticket_sha256=ticket_pin,
                    audit_sha256=audit_pin)

    def reject(self, args):
        with self.assertRaisesRegex(ValueError, "^Invalid scale evidence$"):
            verified_scale_evidence(self.case, **args)

    def test_historical_approval_and_exact_typed_responses(self):
        for code in (200, 409, 429):
            self.event["responseStatus"]["code"] = code
            args = self.export()
            first = verified_scale_evidence(self.case, **args)
            self.assertEqual(first, ScaleEvidence(
                approval=self.approval, delivery_id=self.delivery, event_id=self.event_id,
                response=code, revision=self.ticket["revision"], digest=sha256(self.raw).hexdigest(),
                ticket_pin=args["ticket_sha256"], audit_pin=args["audit_sha256"],
                window_start=datetime.fromtimestamp(999, UTC),
                response_time=datetime(1970, 1, 1, 0, 17, 0, 123456, UTC),
                window_end=datetime.fromtimestamp(1301, UTC)))
            self.assertEqual(verified_scale_evidence(self.case, **args), first)
            with self.assertRaises(FrozenInstanceError):
                first.response = 500

    def test_reverified_approval_must_match_ticket(self):
        args = self.export()
        self.reject(args | dict(approval_signature=b"bad"))
        self.reject(args | dict(approval_signature=self.signature.ljust(73, b"x")))
        for raw in (self.raw + b"\n", canonical_bytes(replace(self.approval, epoch_id=uuid4().hex)),
                    canonical_bytes(replace(self.approval, call_id=uuid4().hex))):
            valid = archive._openssl(self.case, self.keys / "approver", raw)
            self.reject(args | dict(approval=raw, approval_signature=valid))
        for change in (dict(run=uuid4().hex), dict(request=asdict(Scale(cluster="prod-01"))),
                       dict(expected=None), dict(schema=True), dict(revision="bad")):
            self.reject(self.export(ticket=self.ticket | change))
        # Even agreement between both custodians cannot change the approved writer.
        self.ticket["expected"]["writer"] = self.event["writer"] = sha256(b"other").hexdigest()
        self.reject(self.export())

    def test_distinct_signers_pinned_outside_the_case(self):
        for key, name in (("approver", "ticket"), ("approver", "audit"), ("ticket", "audit")):
            args = self.export(**({"issuer": key} if name == "ticket" else {"collector": key}))
            copy = self.keys / "alias.pub"
            copy.write_bytes((self.keys / (key + ".pub")).read_bytes())
            self.reject(args | {name + "_key": copy})
        args = self.export(collector="ticket")
        alias = self.keys / "compressed.pub"
        alias.write_bytes(self.openssl("ec", "-pubin", "-in", "ticket.pub", "-pubout",
                                       "-conv_form", "compressed"))
        self.reject(args | dict(audit_key=alias))
        args = self.export()
        for field in ("ticket_key", "approver_key", "audit_key"):
            inside = self.case / field
            inside.write_bytes(args[field].read_bytes())
            self.reject(args | {field: inside})

    def test_rejects_uncertain_windows_and_mismatched_events(self):
        extra = dict(self.event, seq=2, auditID=str(uuid4()), responseStatus=dict(code=409))
        for change in (dict(cluster="prod-01"), dict(ticket_sha256="a" * 64),
                       dict(window=dict(self.audit["window"], end="1970-01-01T00:22:00Z")),
                       dict(complete=False), dict(lost=1), dict(count=2), dict(count=True),
                       dict(count=0, events=[]), dict(count=2, events=[self.event, self.event]),
                       dict(count=2, events=[self.event, extra])):
            with self.subTest(change=change):
                self.reject(self.export(audit=self.audit | change))
        for change in (dict(seq=2), dict(dryRun=True), dict(stage="RequestReceived"),
                       dict(auditID=str(uuid4())), dict(attempt=uuid4().hex),
                       dict(writer="c" * 64), dict(body_sha256="d" * 64),
                       dict(requestURI="/other"), dict(verb="update"),
                       dict(stageTimestamp="1970-01-01T00:16:38Z"),
                       dict(stageTimestamp=self.audit["window"]["end"]),
                       dict(responseStatus=dict(code=201)), dict(responseStatus=dict(code=500)),
                       dict(responseStatus=dict(code=200.0))):
            with self.subTest(change=change):
                event = self.event | change
                self.reject(self.export(audit=self.audit | dict(events=[event])))

    def test_missing_or_altered_record_is_not_an_outcome(self):
        args = self.export()
        for pin in ("audit_sha256", "ticket_sha256"):
            self.reject(args | {pin: "0" * 64})
        for name in ("ticket", "audit"):
            for suffix in (".json", ".sig"):
                path = self.case / (name + suffix)
                saved = path.read_bytes()
                path.unlink()
                self.reject(args)
                path.write_bytes(saved + b"x")
                self.reject(args)
                path.write_bytes(saved)
        malformed = json.dumps(self.ticket).encode().replace(b'"schema": 1', b'"schema": 1, "schema": 1')
        self.reject(self.export(ticket=malformed))
        for field in ("attempt", "auditID"):
            ticket, event = deepcopy(self.ticket), self.event.copy()
            bad = "0" * 32 if field == "attempt" else "00000000-0000-0000-0000-000000000000"
            ticket["expected"][field] = event[field] = bad
            self.reject(self.export(ticket=ticket, audit=self.audit | dict(events=[event])))
