"""Restart the real dispatch service on loopback with synthetic PPS and sandbox evidence."""
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock, call, patch

from pach_harness import dispatch_pach, live_shell, recovery_demo
from pach_harness.broker_step import execute
from pach_harness.completion_journal import CompletionJournal
from pach_harness.dispatch_review import project_state
from pach_harness.dispatch_server import DispatchServer
from pach_harness.dispatch_store import DispatchStore
from pach_harness.live_pach import PachError, _encode, _sha


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed for ephemeral certificates")
class RecoveryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        sample = Path(__file__).resolve().parents[2] / "evidence/dispatch.json"
        self.sample = json.loads(sample.read_bytes())
        self.binding = self.sample["binding"]
        self.case = self.root / self.binding["project"]
        self.case.mkdir(mode=0o700)
        self.credentials("initial")

    def credentials(self, name):
        self.tls = self.root / name
        self.tls.mkdir()
        _, policy, self.clients = recovery_demo._identities(self.tls, self.case.name)
        self.policy = self.tls / "policy.json"
        self.policy.write_bytes(_encode(policy))
        self.manager = self.clients["manager"]

    @contextmanager
    def serve(self, *, initialize=False):
        db = self.root / "dispatch.sqlite"
        with (closing(DispatchStore(db, ledger_id="a" * 32, initialize=initialize)) as store,
              DispatchServer(("127.0.0.1", 0), store, tls_dir=self.tls / "service",
                             identity_policy=self.policy) as server):
            # Redirect only the pilot's port forward. Both endpoints perform real mTLS.
            def connect(host, port, **options):
                self.assertEqual((host, port), ("127.0.0.1", 18443))
                return HTTPSConnection(*server.server_address, **options)

            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                with patch.object(dispatch_pach, "HTTPSConnection", connect):
                    yield
            finally:
                server.shutdown()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

    def release(self):
        self.assertEqual(self.manager("bind", self.binding), {"state": "bound"})
        receipt = self.clients["worker"]("register", self.binding)
        delivery = self.manager("release", dict(binding=self.binding, receipt=receipt))
        self.assertEqual(delivery["state"], "released")
        # Replace only the old reservation and delivery in the sample PPS proof.
        return dict(self.sample["proof"], output=receipt, sha256=_sha(_encode(receipt)),
                    delivery_id=delivery["delivery_id"])

    def test_same_ids_in_two_tenants_and_fenced_previous_writer(self):
        with self.serve(initialize=True):
            proof = self.release()
            claim = recovery_demo._claim(self.binding, proof)
            peer = Mock(wraps=self.clients["peer"])
            recovery_demo._boundary(dict(self.clients, peer=peer), self.binding, claim)
            other, = [c.args[1] for c in peer.call_args_list if c.args[0] == "bind"]
            for key in ("dispatch_id", "attempt_id", "project"):
                self.assertEqual(other[key], self.binding[key])
            self.assertNotEqual(other["input_commit"], self.binding["input_commit"])
            self.assertEqual(other["tenant"], "peer")
            peer_packet = dict(self.sample["packet"], tenant="peer")
            self.assertEqual(other["packet_sha256"], _sha(_encode(peer_packet)))
            with self.serve():
                self.assertEqual(self.release(), proof)
                with self.assertRaisesRegex(PachError, r"inspect rejected \(403\)"):
                    peer("inspect", self.binding)
                self.assertEqual(peer("inspect", other)["state"], "reserved")
            # The outer server still has a socket, but its older writer generation is fenced.
            with self.assertRaisesRegex(PachError, r"claim rejected \(409\)"):
                self.manager("claim", claim)
        with self.serve():
            self.assertEqual(self.manager("inspect", self.binding)["claims"], 0)
            self.assertEqual(self.manager("claim", claim),
                             dict(claimed=True, delivery_id=proof["delivery_id"]))
            self.assertEqual(peer("inspect", other)["claims"], 0)

    def test_unconfirmed_execution_stays_claimed_without_another_attempt(self):
        shell = Mock(spec=["run"])
        shell.run.side_effect = live_shell.LiveShellError("Unconfirmed disposal")
        with self.serve(initialize=True):
            proof = self.release()
            with self.assertRaises(live_shell.LiveShellError):
                execute(self.manager, shell, self.binding, proof)
        with self.serve():
            manager = Mock(wraps=self.manager)
            journal = CompletionJournal(self.case)
            with self.assertRaisesRegex(PachError, "Missing or unavailable"):
                journal.reconcile(manager, self.binding, proof)
            # A well-formed but unrelated receipt must not authorize recovery either.
            journal.record(self.binding, self.sample["proof"], self.sample["execution"])
            with self.assertRaises(PachError):
                CompletionJournal(self.case).reconcile(manager, self.binding, proof)
            manager.assert_not_called()
            self.assertEqual(self.manager("inspect", self.binding), dict(
                state="claimed", claims=1, deliveries=1, reservations=1, receipt=proof["output"]))
            view = project_state(self.clients["reviewer"], self.binding)
            self.assertEqual((view["outcome"], view["guidance"]), ("unknown", "hold"))
        shell.run.assert_called_once()

    def test_dropped_completion_reply_restores_exact_result_by_inspection(self):
        shell = Mock(spec=["run"])
        sample = self.sample["execution"]
        sandbox = {k: sample[k] for k in ("sandbox_id", "deleted", "result", "policy_sha256")}
        shell.run.side_effect = lambda **step: dict(
            sandbox, step_sha256=_sha(live_shell._encode(step)))
        with self.serve(initialize=True):
            proof = self.release()
        with self.serve():
            result = execute(self.manager, shell, self.binding, proof)
            self.assertEqual(result, dict(sample, delivery_id=proof["delivery_id"]))
            CompletionJournal(self.case).record(self.binding, proof, result)
        with self.serve():
            manager = Mock(wraps=self.manager)
            recovery_demo._lost_reply(CompletionJournal(self.case), manager, self.binding, proof)
            body = dict(recovery_demo._claim(self.binding, proof), execution=result)
            self.assertEqual(manager.call_args_list,
                             [call("inspect", self.binding), call("complete", body)])
        self.credentials("replacement")
        with self.serve():
            manager = Mock(wraps=self.manager)
            restored = CompletionJournal(self.case).reconcile(manager, self.binding, proof)
            manager.assert_called_once_with("inspect", self.binding)
            self.assertEqual(restored, dict(
                state="completed", claims=1, deliveries=1, reservations=1,
                receipt=proof["output"], execution=result))
            view = project_state(self.clients["reviewer"], self.binding)
            self.assertEqual((view["outcome"], view["guidance"]), ("recorded", "review"))
            with self.assertRaisesRegex(PachError, r"complete rejected \(403\)"):
                self.clients["peer"]("complete", body)
        shell.run.assert_called_once()
