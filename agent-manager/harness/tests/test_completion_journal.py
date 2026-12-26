"""Exercise the broker-to-manager handoff with local files and SQLite only."""

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from pach_harness import live_shell
from pach_harness.completion_journal import CompletionJournal
from pach_harness.dispatch_store import DispatchStore
from pach_harness.live_pach import PachError, _encode, _sha


class CompletionJournalTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sample = json.loads((Path(__file__).resolve().parents[2] /
                             "evidence/dispatch.json").read_bytes())
        self.binding = sample["binding"]
        self.case = root / self.binding["project"]
        self.case.mkdir(mode=0o700)
        self.path = self.case / "execution.json"
        self.journal = CompletionJournal(self.case)

        # Rebind the published synthetic task to this store's fresh reservation and delivery.
        self.database = root / "dispatch.sqlite"
        self.store = DispatchStore(self.database)
        self.addCleanup(lambda: self.store.close())
        self.store.bind(self.binding)
        receipt = self.store.register(self.binding)
        delivery = self.store.release(self.binding, receipt)["delivery_id"]
        self.proof = dict(sample["proof"], output=receipt, sha256=_sha(_encode(receipt)),
                          delivery_id=delivery)
        self.execution = dict(sample["execution"], delivery_id=delivery)
        self.body = dict(binding=self.binding, reservation_id=receipt["reservation_id"],
                         delivery_id=delivery, execution=self.execution)
        self.assertTrue(self.store.claim(self.binding, receipt["reservation_id"], delivery)["claimed"])
        self.manager = Mock(side_effect=self.route)

    def route(self, operation, body):
        if operation == "inspect":
            self.assertEqual(body, self.binding)
            return self.store.inspect(body)
        self.assertEqual(operation, "complete")
        self.assertEqual(_encode(body), _encode(self.body))
        return self.store.complete(**body)

    def record(self):
        self.journal.record(self.binding, self.proof, self.execution)

    def recover(self):
        return CompletionJournal(self.case).reconcile(self.manager, self.binding, self.proof)

    def test_restart_completes_once_then_only_inspects(self):
        self.record()
        self.store.close()
        self.store = DispatchStore(self.database)
        state = self.recover()
        self.assertEqual(state, self.store.inspect(self.binding))
        self.assertEqual(state["state"], "completed")
        self.assertEqual(state["execution"], self.execution)
        self.assertEqual(self.recover(), state)
        inspect = call("inspect", self.binding)
        self.assertEqual(self.manager.call_args_list,
                         [inspect, call("complete", self.body), inspect, inspect])

    def test_lost_reply_does_not_repeat_committed_completion(self):
        self.record()

        def lose_reply(operation, body):
            reply = self.route(operation, body)
            if operation == "complete":
                raise PachError("Lost acknowledgement")
            return reply

        self.manager.side_effect = lose_reply
        with self.assertRaises(PachError):
            self.recover()
        self.assertEqual(self.recover()["execution"], self.execution)
        self.assertEqual([c.args[0] for c in self.manager.call_args_list],
                         ["inspect", "complete", "inspect"])

    def test_lost_request_resubmits_only_after_fresh_inspection(self):
        self.record()
        before = self.path.read_bytes()
        self.manager.side_effect = [self.store.inspect(self.binding), TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.recover()
        self.assertEqual(self.path.read_bytes(), before)
        self.manager.side_effect = self.route
        self.assertEqual(self.recover()["state"], "completed")
        inspect, complete = call("inspect", self.binding), call("complete", self.body)
        self.assertEqual(self.manager.call_args_list,
                         [inspect, complete, inspect, complete, inspect])

    def test_acknowledgement_alone_cannot_confirm_completion(self):
        self.record()
        claimed = self.store.inspect(self.binding)
        ack = dict(state="completed", delivery_id=self.proof["delivery_id"])
        self.manager.side_effect = [claimed, ack, claimed]
        with self.assertRaises(PachError):
            self.recover()
        self.assertEqual(self.manager.call_args_list[-1], call("inspect", self.binding))
        self.manager.side_effect = [claimed, dict(ack, delivery_id="0" * 32)]
        with self.assertRaises(PachError):
            self.recover()

    def test_ambiguous_or_wrong_manager_state_never_grants_or_completes(self):
        self.record()
        claimed = self.store.inspect(self.binding)
        other = dict(self.proof["output"], reservation_id="0" * 32)
        for change in (dict(state="released", claims=0), dict(state="unknown"), dict(claims=True),
                       dict(deliveries=2), dict(reservations=0), dict(receipt=other), dict(extra=1),
                       dict(state="completed"), dict(state="completed", execution=dict(
                           self.execution, sandbox_id="different"))):
            with self.subTest(change=change):
                self.manager.reset_mock()
                self.manager.side_effect = [dict(claimed, **change)]
                with self.assertRaises(PachError):
                    self.recover()
                self.manager.assert_called_once_with("inspect", self.binding)

    def test_no_journal_after_claim_never_reissues_work(self):
        self.assertEqual(self.store.inspect(self.binding)["state"], "claimed")
        with self.assertRaises(PachError):
            self.recover()
        self.manager.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_record_requires_exact_disposed_capacity_result(self):
        self.assertEqual(self.execution["policy_sha256"], _sha(live_shell._encode(live_shell._POLICY)))
        for change in (dict(delivery_id="0" * 32), dict(deleted=False), dict(deleted=1),
                       dict(sandbox_id="../other"), dict(policy_sha256="0" * 64),
                       dict(result=dict(decision="PASS", shortfall_m=0)),
                       dict(result=dict(decision="HOLD", shortfall_m=100.0)),
                       dict(result=dict(self.execution["result"], action="write")),
                       dict(extra="unexpected")):
            with self.subTest(change=change), self.assertRaises(PachError):
                self.journal.record(self.binding, self.proof, dict(self.execution, **change))
        with self.assertRaises(PachError):
            self.journal.record(self.binding, dict(self.proof, data_processed=0), self.execution)
        self.assertFalse(self.path.exists())

    def test_release_substitution_and_corruption_stop_before_contact(self):
        self.record()
        other = dict(self.proof["output"], reservation_id="0" * 32)
        for proof in (dict(self.proof, output=other, sha256=_sha(_encode(other))),
                      dict(self.proof, delivery_id="0" * 32), dict(self.proof, pipeline_version=True)):
            with self.subTest(proof=proof), self.assertRaises(PachError):
                self.journal.reconcile(self.manager, self.binding, proof)
        raw = self.path.read_bytes()
        changed = dict(self.execution, sandbox_id="another-valid-id")
        for malformed in (raw[:-1], b" " + raw, b"{" + b'"schema":1,' + raw[1:],
                          _encode(dict(json.loads(raw), execution=changed)), b"x" * 16385):
            self.path.write_bytes(malformed)
            with self.assertRaises(PachError):
                self.recover()
        self.manager.assert_not_called()

    def test_file_and_directory_synced_without_overwrite(self):
        sync = os.fsync
        order = []

        def observe(fd):
            order.append("file" if stat.S_ISREG(os.fstat(fd).st_mode) else "directory")
            self.assertEqual(self.path.exists(), order[-1] == "directory")
            sync(fd)

        with patch("os.fsync", side_effect=observe):
            self.record()
        self.assertEqual(order, ["file", "directory"])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        before = self.path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.journal.record(self.binding, self.proof, dict(self.execution, sandbox_id="other"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.case.iterdir()), [self.path])

    def test_failed_sync_publishes_nothing_and_links_are_refused(self):
        with patch("os.fsync", side_effect=OSError("disk error")), self.assertRaises(OSError):
            self.record()
        self.assertFalse(list(self.case.iterdir()))
        self.record()
        sibling = self.case / "sibling"
        self.path.rename(sibling)
        self.path.symlink_to(sibling)
        with self.assertRaises(PachError):
            self.recover()
        with self.assertRaises(FileExistsError):
            self.record()
        self.manager.assert_not_called()
