"""Synthetic command transport shared by offline and disposable PostgreSQL checks."""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from pach_harness import broker_step, live_shell
from pach_harness.dispatch_pach import RegistrationPach, TENANT
from pach_harness.live_pach import PachError, _encode, _sha
from pach_harness.postgres_store import Delivery
from pach_harness.registration_bridge import RegistrationBridge

if __package__:
    from .test_live_pach import Cluster, PROJECT
else:
    from test_live_pach import Cluster, PROJECT


class Fixture:
    """Only the SQL store is replaced in the offline variant."""

    def __init__(self, case, store):
        self.case = Path(case)
        self.ledger_id = uuid4().hex
        self.bridge = RegistrationBridge(self.case, store, self.ledger_id, initialize=True)
        self.cluster = Cluster()
        self.pach = self.reader()
        self.pach.provision()
        self.shell = Mock()
        self.shell.run.side_effect = self.sandbox

    def reader(self):
        pach = RegistrationPach(project=PROJECT, manager=self.bridge.manager, pachctl="never-called")
        pach._cmd = self.cluster
        return pach

    def restart(self, store):
        self.bridge.close()
        self.bridge = RegistrationBridge(self.case, store, self.ledger_id)

    def close(self):
        self.bridge.close()

    def register(self):
        binding = self.pach.dispatch
        commit = binding["input_commit"]
        receipt = self.bridge.ledger.register(binding)
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(receipt))
        self.cluster.job_changes["details"] = {
            "input": {"pfs": dict(project=PROJECT, repo="tasks", repo_type="user", name="tasks",
                                  branch="master", glob="/task.json", commit=commit)},
            "transform": self.pach._job_transform(),
        }

    def sandbox(self, *, source, payload):
        if (source != broker_step._STEP or payload != json.loads(broker_step.TASK)
                or self.bridge.ledger.inspect(self.pach.dispatch)["state"] != "claimed"):
            raise ValueError("Unclaimed or unexpected step")
        return dict(sandbox_id="synthetic", deleted=True,
                    step_sha256=_sha(live_shell._encode(dict(source=source, payload=payload))),
                    policy_sha256=_sha(live_shell._encode(live_shell._POLICY)),
                    result=dict(decision="HOLD", shortfall_m=100))


class Offline:
    tenant, project = TENANT, PROJECT

    def __init__(self):
        self.run_id = uuid4()
        self.bound = self.delivery = None
        self.calls = 0

    @contextmanager
    def _transaction(self):
        yield self

    def execute(self, sql, args):
        if "pam.open_run" in sql:
            self.bound = args
        elif "FROM pam.runs" not in sql or args != (TENANT, PROJECT, self.bound[0], self.bound[2]):
            raise ValueError("Different binding")

    def fetchone(self):
        return (self.run_id,)

    def enqueue_existing(self, run_id, request, digest, call, payload):
        if run_id != self.run_id or (request, PROJECT, digest) != self.bound or self.delivery:
            raise ValueError("Invalid delivery")
        self.delivery = Delivery(self.run_id, uuid4(), request, call, digest, payload, "queued", 0, None)
        return self.delivery

    def dispatch(self, delivery, worker, fn, *, seconds):
        self.calls += 1
        self.delivery = replace(self.delivery, state="in_flight", fence=1)
        try:
            result = fn(self.delivery)
        except Exception:
            result = None
        self.delivery = replace(self.delivery, state="confirmed" if result else "unknown", receipt_sha256=result)
        return self.delivery

    def inspect(self, delivery):
        if self.delivery.delivery_id != delivery:
            raise ValueError("Wrong delivery")
        return self.delivery


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.store = Offline()
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.fx = Fixture(self.root / "case", self.store)
        self.addCleanup(self.fx.close)

    def submit(self):
        fx = self.fx
        commit = fx.bridge.submit(fx.pach)
        fx.register()
        return commit

    def test_prebound_once_and_reopened_with_exact_proof(self):
        fx = self.fx

        def command(*args, **kwargs):
            if args[:2] == ("put", "file"):
                binding = fx.pach.dispatch
                raw = (fx.case / "binding.json").read_bytes()
                self.assertEqual(self.store.bound, (UUID(binding["dispatch_id"]), PROJECT, _sha(raw)))
                self.assertEqual(fx.bridge.ledger.inspect(binding)["state"], "bound")
                self.assertEqual(_encode(json.loads(raw)["packet"]), kwargs["data"])
                self.assertIsNone(self.store.delivery)
            return fx.cluster(*args, **kwargs)

        fx.pach._cmd = command
        fx.cluster.lose_reply = ("put", "file")
        self.submit()
        proof = fx.bridge.verify(fx.pach)
        self.assertIsNone(self.store.delivery)
        fx.restart(self.store)
        record = fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        self.assertEqual(record.payload_sha256, _sha(_encode(proof)))
        self.assertEqual(record.state, "confirmed")
        fx.restart(self.store)
        self.assertEqual(fx.bridge.status(), "confirmed")
        with self.assertRaises(PachError):
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        fx.shell.run.assert_called_once()
        self.assertEqual(fx.cluster.commands.count(("put", "file")), 1)
        self.assertEqual(self.store.calls, 1)
        (fx.case / "native.json").unlink()
        self.assertEqual(fx.bridge.status(), "verification_hold")

    def test_ambiguous_upload_is_a_permanent_hold(self):
        fx = self.fx

        def fail(*args, **kwargs):
            if args[:2] in (("put", "file"), ("get", "file")):
                raise PachError("upload unavailable")
            return fx.cluster(*args, **kwargs)

        fx.pach._cmd = fail
        with self.assertRaises(PachError):
            self.submit()
        self.assertIsNotNone(self.store.bound)
        fx.restart(self.store)
        self.assertEqual(fx.bridge.status(), "upload_hold")
        fresh = fx.reader()
        fresh.provision()
        with self.assertRaises(FileExistsError):
            fx.bridge.submit(fresh)
        with self.assertRaises(PachError):
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        self.assertEqual(fx.cluster.commands.count(("start", "commit")), 1)
        self.assertIsNone(self.store.delivery)
        fx.shell.run.assert_not_called()

    def test_missing_postgres_ack_blocks_upload_and_republication(self):
        fx = self.fx
        with patch.object(self.store, "fetchone", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                fx.bridge.submit(fx.pach)
        fx.restart(self.store)
        self.assertEqual(fx.bridge.status(), "upload_hold")
        self.assertNotIn(("put", "file"), fx.cluster.commands)
        fresh = fx.reader()
        fresh.provision()
        with self.assertRaises(FileExistsError):
            fx.bridge.submit(fresh)

    def test_provenance_mismatch_blocks_release(self):
        fx = self.fx
        self.submit()
        fx.cluster.output_changes["direct_provenance"] = []
        with self.assertRaises(PachError):
            fx.bridge.verify(fx.pach)
        self.assertEqual(fx.bridge.status(), "verification_hold")
        self.assertEqual(fx.bridge.ledger.inspect(fx.pach.dispatch)["deliveries"], 0)
        self.assertIsNone(self.store.delivery)

    def test_lost_release_ack_reuses_unclaimed_delivery_only(self):
        fx = self.fx
        self.submit()
        original = fx.bridge.ledger.release

        def lost(*args):
            original(*args)
            raise TimeoutError

        with patch.object(fx.bridge.ledger, "release", side_effect=lost):
            with self.assertRaises(TimeoutError):
                fx.bridge.verify(fx.pach)
        self.assertTrue((fx.case / "native.json").exists())
        self.assertFalse((fx.case / "release.json").exists())
        fx.restart(self.store)
        self.assertEqual(fx.bridge.execute(fx.reader(), fx.shell, uuid4()).state, "confirmed")
        self.assertEqual(fx.bridge.ledger.inspect(fx.pach.dispatch)["claims"], 1)

    def test_mismatched_receipt_or_changed_input_cannot_dispatch(self):
        fx = self.fx
        commit = self.submit()
        proof = fx.bridge.verify(fx.pach)
        fx.restart(self.store)
        for bad in (dict(proof, delivery_id=uuid4().hex),
                    dict(proof, output=dict(proof["output"], reservation_id=uuid4().hex))):
            (fx.case / "release.json").write_bytes(_encode(bad))
            with self.assertRaises(PachError):
                fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        (fx.case / "release.json").write_bytes(_encode(proof))
        fx.cluster.files["tasks@" + commit] = ("/task.json", b"{}")
        with self.assertRaises(PachError):
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        self.assertIsNone(self.store.delivery)
        fx.shell.run.assert_not_called()

    def test_reconnected_store_missing_original_run_cannot_enqueue(self):
        fx = self.fx
        self.submit()
        fx.bridge.verify(fx.pach)
        reader = fx.reader()
        recover = reader.recover_release

        def changed(*args, **kwargs):
            proof = recover(*args, **kwargs)
            self.store.run_id = uuid4()
            return proof

        reader.recover_release = changed
        with self.assertRaisesRegex(ValueError, "Invalid delivery"):
            fx.bridge.execute(reader, fx.shell, uuid4())
        self.assertIsNone(self.store.delivery)
        self.assertEqual(fx.bridge.ledger.inspect(fx.pach.dispatch)["claims"], 0)
        fx.shell.run.assert_not_called()

    def test_detached_proof_cannot_supply_delivery_identity(self):
        fx = self.fx
        self.submit()
        fx.bridge.verify(fx.pach)
        path = fx.case / "native.json"
        raw = path.read_bytes()
        altered = _encode(dict(json.loads(raw), delivery_id=uuid4().hex))
        path.write_bytes(altered)
        with self.assertRaises(PachError):
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        self.assertIsNone(self.store.delivery)
        fx.shell.run.assert_not_called()
        path.write_bytes(raw)
        self.assertEqual(fx.bridge.execute(fx.reader(), fx.shell, uuid4()).state, "confirmed")
        path.write_bytes(altered)
        with self.assertRaises(PachError):
            fx.bridge.status()

    def test_substituted_postgres_delivery_cannot_consume_the_claim(self):
        fx = self.fx
        self.submit()
        fx.bridge.verify(fx.pach)

        def substitute(delivery, worker, callback, *, seconds):
            callback(replace(self.store.delivery, state="in_flight", call_id=uuid4()))

        with patch.object(self.store, "dispatch", side_effect=substitute):
            with self.assertRaises(PachError):
                fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        self.assertEqual(fx.bridge.ledger.inspect(fx.pach.dispatch)["claims"], 0)
        fx.shell.run.assert_not_called()

    def test_wrong_execution_cannot_confirm_or_repeat(self):
        fx = self.fx
        self.submit()
        fx.bridge.verify(fx.pach)
        fx.shell.run.side_effect = TimeoutError
        self.assertEqual(fx.bridge.execute(fx.reader(), fx.shell, uuid4()).state, "unknown")
        fx.restart(self.store)
        self.assertEqual(fx.bridge.status(), "execution_hold")
        self.assertEqual(fx.bridge.ledger.inspect(fx.pach.dispatch)["state"], "claimed")
        with self.assertRaises(PachError):
            fx.bridge.execute(fx.reader(), fx.shell, uuid4())
        fx.shell.run.assert_called_once()

    def test_rejects_wrong_scope_and_ledger(self):
        self.store.tenant = "other"
        with self.assertRaises(PachError):
            RegistrationBridge(self.root / "other", self.store, uuid4().hex, initialize=True)
        self.store.tenant = TENANT
        with self.assertRaises(PachError):
            RegistrationBridge(self.fx.case, self.store, uuid4().hex)
