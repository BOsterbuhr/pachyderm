"""Offline replay of the two published host trees using synthetic producer identities."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from pach_harness import envelopes
from pach_harness.event_ingest import Assignment, EventIngest
from pach_harness.native_identity import Principal


ROOT = Path(__file__).resolve().parents[2] / "evidence"
PINS = {"host-hold.json": "f135de53590170edca8ff035e72acc5b0d08d191df2363740435bf60da23218f",
        "host-pass.json": "2dda073520b0cc0937b0c1aa7cfd5be24c59adc2124b4a2b0fec66a0deb622c6"}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class IngestTests(unittest.TestCase):
    def fixture(self, name="host-hold.json"):
        raw = (ROOT / name).read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), PINS[name])
        tree = json.loads(raw)
        run, project = tree["run_id"], tree["project"]
        self.owner = Principal("coordinator", "pilot", project, "manager", "robot:coordinator")
        self.child = Principal("capacity", "pilot", project, "worker", "robot:capacity")
        self.identities = {"parent": self.owner, "child": self.child}
        self.auth = Mock(side_effect=lambda key, **scope: self.identities[key])
        self.steps, self.wire = [], {}
        for event in tree["events"]:
            seq, actor = event["seq"], event["agent_id"]
            step = sha256(canonical(dict(schema=1, run=run, actor=actor, turn=seq))).hexdigest()[:32]
            self.wire[seq] = canonical(dict(version=envelopes.VERSION, event=event, run_id=run))
            producer = self.owner if actor == "a1" else self.child
            self.steps.append(Assignment(run, seq, step, producer, actor, event["tool"],
                                         sha256(self.wire[seq]).hexdigest()))
        self.options = dict(run_id=run, tenant="pilot", project=project, expected=8,
                            assignments=self.steps, authenticate=self.auth)
        return EventIngest(**self.options)

    def deliver(self, stream, seq, **kwargs):
        step = self.steps[seq - 1]
        return stream.ingest(kwargs.get("key", "child" if step.actor == "a2" else "parent"),
                             step.step_id, kwargs.get("raw", self.wire[seq]))

    def test_two_real_histories_out_of_order_and_exact_retry(self):
        for name in PINS:
            with self.subTest(name=name):
                stream = self.fixture(name)
                self.assertEqual(stream.report()["gaps"], list(range(1, 9)))
                for seq in (4, 2, 1, 6):
                    self.assertTrue(self.deliver(stream, seq))
                partial = dict(expected=8, received=[1, 2, 4, 6], gaps=[3, 5, 7, 8],
                               contiguous_through=2, out_of_order=[2, 4, 6],
                               completeness="partial", target_effect="unknown")
                self.assertEqual(stream.report(), partial)
                self.assertFalse(self.deliver(stream, 2))
                self.auth.assert_called_with("child", tenant="pilot", project=self.owner.project, role="worker",
                                             run_id=self.steps[1].run_id, step_id=self.steps[1].step_id)
                self.assertEqual(stream.report(), partial)
                for seq in (3, 5, 7, 8):
                    self.assertTrue(self.deliver(stream, seq))
                self.assertEqual(stream.report(), dict(partial, gaps=[], contiguous_through=8,
                                                       received=list(range(1, 9)), completeness="complete"))
                self.assertEqual(self.auth.call_count, 9)

    def test_foreign_producer_and_revoked_retry_are_denied(self):
        stream = self.fixture()
        with self.assertRaises(PermissionError):
            self.deliver(stream, 1, key="child")
        self.assertTrue(self.deliver(stream, 1))
        for change in (dict(subject="other"), dict(principal="robot:other"), dict(tenant="other"),
                       dict(project="other"), dict(role="worker")):
            self.identities["parent"] = replace(self.owner, **change)
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.deliver(stream, 1)
        self.auth.side_effect = RuntimeError("private credential")
        with self.assertRaisesRegex(PermissionError, "^event_denied$"):
            self.deliver(stream, 1)
        self.assertEqual(stream.report()["received"], [1])

    def test_reject_missing_or_unbound_assignments(self):
        self.fixture()
        first, *rest = self.steps
        for first_step in (replace(first, seq=True), replace(first, step_id=rest[0].step_id),
                           replace(first, run_id="other"), replace(first, actor="a2"),
                           replace(first, tool="shell"), replace(first, sha256="x" * 64),
                           replace(first, producer=replace(self.owner, role="observer")),
                           replace(first, producer=replace(self.owner, project="other"))):
            with self.assertRaises(ValueError):
                EventIngest(**dict(self.options, assignments=[first_step, *rest]))
        for change in (dict(expected=True), dict(expected=211), dict(assignments=rest),
                       dict(assignments=self.steps[:-1]), dict(authenticate=None)):
            with self.assertRaises(ValueError):
                EventIngest(**dict(self.options, **change))

    def test_legacy_changed_bytes_and_conflicting_slot(self):
        stream = self.fixture()
        self.steps[0] = replace(self.steps[0], tool="complete")
        row = json.loads(self.wire[1])
        self.assertEqual(envelopes.read_event(row["run_id"], canonical(row["event"])), row)
        with self.assertRaises(PermissionError):
            stream.ingest("parent", "0" * 32, self.wire[1])
        for raw in (canonical(row["event"]), canonical(dict(row, run_id="other")),
                    canonical(dict(row, version="v2")), b'{"event":{},' + self.wire[1][1:],
                    canonical(dict(row, event=dict(row["event"], detail="Edited"))), self.wire[3]):
            with self.assertRaises(ValueError):
                self.deliver(stream, 1, raw=raw)
        self.assertEqual(stream.report()["received"], [])
        self.assertTrue(self.deliver(stream, 1))
        with self.assertRaisesRegex(ValueError, "conflicting_event"):
            self.deliver(stream, 1, raw=self.wire[1] + b" ")
        self.assertFalse(self.deliver(stream, 1))
        self.assertEqual(stream.report()["received"], [1])

    def test_canonical_digest_and_exact_wire_retry_are_distinct(self):
        stream = self.fixture()
        pretty = json.dumps(json.loads(self.wire[1]), indent=2).encode()
        self.assertTrue(self.deliver(stream, 1, raw=pretty))
        self.assertFalse(self.deliver(stream, 1, raw=pretty))
        with self.assertRaisesRegex(ValueError, "conflicting_event"):
            self.deliver(stream, 1)

    def repin(self, **changes):
        self.fixture()
        row = json.loads(self.wire[1])
        row["event"].update(changes)
        self.wire[1] = canonical(row)
        self.steps[0] = replace(self.steps[0], sha256=sha256(self.wire[1]).hexdigest())
        return EventIngest(**self.options)

    def test_digest_alone_cannot_authorize_a_malformed_event(self):
        for change in (dict(at="2026-12-31"), dict(at="2026-12-26T13:59:59"),
                       dict(at="2026-12-26T13:59:59-04:00"), dict(at="2026-02-30T00:00:00Z"),
                       dict(seq=3), dict(agent_id="a2"), dict(tool="complete"), dict(kind="complete"),
                       dict(detail="Bearer private"), dict(summary="token=private")):
            stream = self.repin(**change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^invalid_event$"):
                self.deliver(stream, 1)
            self.assertEqual(stream.report()["received"], [])

    def test_chronology_across_missing_slots_in_either_arrival_order(self):
        for first, second in ((1, 3), (3, 1)):
            stream = self.repin(at="2027-01-01T00:00:00Z")
            self.deliver(stream, first)
            with self.assertRaisesRegex(ValueError, "event_time_order"):
                self.deliver(stream, second)
            self.assertEqual(stream.report()["received"], [first])

    def test_concurrent_duplicates_accept_once(self):
        stream = self.fixture()
        with ThreadPoolExecutor(4) as pool:
            accepted = list(pool.map(lambda seq: self.deliver(stream, seq), [1] * 12))
        self.assertEqual(sum(accepted), 1)
        self.assertEqual(stream.report()["received"], [1])
