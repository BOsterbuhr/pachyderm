"""Checks for release at the trusted host and the native job boundary."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from pach_harness.broker_step import TASK, _verify
from pach_harness.dispatch_pach import RegistrationPach
from pach_harness.dispatch_store import DispatchStore
from pach_harness.live_pach import PachError, _encode, _json

if __package__:
    from .test_live_pach import Cluster, PROJECT
else:
    from test_live_pach import Cluster, PROJECT


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Cluster()
        self.history = []
        self.receipt = {}
        self.client = RegistrationPach(project=PROJECT, manager=self.manager, pachctl="pachctl")
        self.client._cmd = self.cluster
        self.client.provision()

    def manager(self, action, body):
        self.history.append(action)
        if action == "bind":
            self.assertEqual(self.cluster.commands[-1], ("start", "commit"))
            self.receipt = dict(body, reservation_id="e" * 32)
            return {"state": "bound"}
        if action == "inspect":
            return {"receipt": self.receipt}
        self.assertEqual(action, "release")
        self.assertEqual(body["receipt"], self.receipt)
        return {"state": "released", "delivery_id": "f"*32}

    def submit(self, task=b"synthetic"):
        commit = self.client.submit(task, lambda *args: self.history.append("saved"))
        self.assertEqual(self.history, ["saved", "bind"])
        self.cluster.job_changes["details"] = {
            "input": {"pfs": dict(project=PROJECT, repo="tasks", repo_type="user", name="tasks",
                                  branch="master", glob="/task.json", commit=commit)},
            "transform": self.client._job_transform(),
        }
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        return commit

    def released(self):
        commit = self.submit(TASK)
        binding = self.client.dispatch
        packet = _json(self.cluster.files["tasks@" + commit][1])
        proof = self.client.verify_and_release()
        self.state = dict(state="released", reservations=1, deliveries=1, claims=0,
                          receipt=proof["output"])
        self.reply = dict(state="released", delivery_id=proof["delivery_id"])
        self.cluster.commands.clear()
        return binding, packet, proof

    def fresh_client(self, project=PROJECT, replies=None):
        if replies is None:
            replies = [self.state, self.state, self.reply, self.state]
        client = RegistrationPach(project=project, manager=Mock(side_effect=replies), pachctl="pachctl")
        client._cmd = self.cluster
        return client

    def test_companion_run_id_is_pinned_before_upload(self):
        with self.assertRaises(PachError):
            self.client.submit(TASK, self.fail, run_id="not-a-run")
        self.assertEqual(self.cluster.count, 0)
        self.client.submit(TASK, lambda *_: None, run_id="a"*32)
        self.assertEqual(self.client.dispatch["dispatch_id"], "a"*32)
        key = "tasks@" + self.client.dispatch["input_commit"]
        self.assertEqual(_json(self.cluster.files[key][1])["dispatch_id"], "a"*32)

    def test_recover_rereads_existing_job_and_delivery_without_writes_or_claim(self):
        binding, packet, proof = self.released()
        client = self.fresh_client()
        self.assertEqual(client.recover_release(binding, packet, proof), proof)
        inspect = call("inspect", binding)
        release = call("release", dict(binding=binding, receipt=proof["output"]))
        self.assertEqual(client.manager.call_args_list, [inspect, inspect, release, inspect])
        read = [("wait", "commit"), ("list", "file"), ("get", "file")]
        self.assertEqual(self.cluster.commands,
                         [("inspect", "pipeline"), *read, ("wait", "job"), *read])
        for used in (self.client, client):
            with self.assertRaises(PachError):
                used.recover_release(binding, packet, proof)
        with self.assertRaises(PachError):
            client.submit(TASK, lambda *args: None)

    def test_recover_lost_release_reply_after_host_and_ledger_restart(self):
        commit = self.submit(TASK)
        binding = self.client.dispatch
        packet = _json(self.cluster.files["tasks@" + commit][1])
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = directory / "dispatch.sqlite"
        journal = directory / "native.json"
        deliveries = []

        def save(native):
            self.assertNotIn("delivery_id", native)
            self.assertEqual(store.inspect(binding)["state"], "reserved")
            journal.write_bytes(_encode(native))
            # Even nested mutations by the callback must not change the release.
            native["output"].clear()

        def manager(action, body):
            if action == "inspect":
                return store.inspect(body)
            self.assertEqual(action, "release")
            self.assertEqual(_json(journal.read_bytes())["output"], body["receipt"])
            result = store.release(**body)
            deliveries.append(result["delivery_id"])
            if len(deliveries) == 1:
                raise PachError("Lost reply")
            return result

        with closing(DispatchStore(path)) as store:
            store.bind(binding)
            receipt = store.register(binding)
            self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(receipt))
            self.client.manager = manager
            with self.assertRaisesRegex(PachError, "Lost reply"):
                self.client.verify_and_release(before_release=save)

        with closing(DispatchStore(path)) as store:
            client = RegistrationPach(project=PROJECT, manager=manager, pachctl="pachctl")
            client._cmd = self.cluster
            native = _json(journal.read_bytes())
            recovered = client.recover_release(binding, packet, native, unconfirmed=True)
            self.assertEqual(deliveries, [deliveries[0], deliveries[0]])
            self.assertEqual(recovered, dict(native, delivery_id=deliveries[0]))
            self.assertEqual(store.inspect(binding), dict(
                state="released", reservations=1, deliveries=1, claims=0, receipt=receipt))
            self.assertEqual(self.cluster.commands.count(("start", "commit")), 1)

    def test_journal_failure_prevents_release_and_invalid_pps_prevents_journal(self):
        self.submit(TASK)
        save = Mock(side_effect=OSError("Journal unavailable"))
        with patch.dict(self.cluster.output_changes, direct_provenance=[]):
            with self.assertRaises(PachError):
                self.client.verify_and_release(before_release=save)
        save.assert_not_called()
        with self.assertRaises(OSError):
            self.client.verify_and_release(before_release=save)
        save.assert_called_once()
        self.assertNotIn("release", self.history)

    def test_unconfirmed_requires_exact_native_proof_and_explicit_mode(self):
        binding, packet, proof = self.released()
        native = dict(proof)
        del native["delivery_id"]
        with self.assertRaises(PachError):
            _verify(binding, native)
        for value, mode in ((native, False), (native, 1), (proof, True), (None, True), ({}, True),
                            (dict(native, delivery_id=None), True), (dict(native, job="b"*32), True),
                            (dict(native, pipeline_version=True), True), (dict(native, output={}), True)):
            with self.subTest(value=value, mode=mode):
                client = self.fresh_client()
                with self.assertRaises(PachError):
                    client.recover_release(binding, packet, value, unconfirmed=mode)
                client.manager.assert_not_called()
        self.assertEqual(self.cluster.commands, [])

    def test_unconfirmed_refuses_reserved_or_claimed_without_releasing(self):
        binding, packet, native = self.released()
        del native["delivery_id"]
        for state in (dict(self.state, state="reserved", deliveries=0),
                      dict(self.state, state="claimed", claims=1)):
            client = self.fresh_client(replies=[state])
            with self.assertRaises(PachError):
                client.recover_release(binding, packet, native, unconfirmed=True)
            client.manager.assert_called_once_with("inspect", binding)
        self.assertEqual(self.cluster.commands, [])

    def test_unconfirmed_still_requires_a_valid_delivery_response(self):
        binding, packet, native = self.released()
        del native["delivery_id"]
        for reply in (dict(state="released"), dict(self.reply, delivery_id="invalid")):
            client = self.fresh_client(replies=[self.state, self.state, reply])
            with self.assertRaises(PachError):
                client.recover_release(binding, packet, native, unconfirmed=True)

    def test_stopped_pipeline_only_permitted_on_recovery_without_revision_drift(self):
        material = self.released()

        def stopped(*args, **kwargs):
            raw = self.cluster(*args, **kwargs)
            if args[:2] == ("inspect", "pipeline"):
                return _encode(dict(_json(raw), stopped=True))
            return raw

        self.client._cmd = stopped
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        client = self.fresh_client()
        client._cmd = stopped
        self.assertEqual(client.recover_release(*material), material[2])
        self.assertNotIn(("start", "pipeline"), self.cluster.commands)
        self.cluster.spec["outputBranch"] = "other"
        client = self.fresh_client()
        client._cmd = stopped
        with self.assertRaises(PachError):
            client.recover_release(*material)
        client.manager.assert_called_once_with("inspect", material[0])

    def test_recovery_rejects_invalid_local_material_before_contact(self):
        binding, packet, proof = self.released()
        for changes in ({"binding": dict(binding, schema=True)},
                        {"packet": dict(packet, schema=True)}, {"packet": None},
                        {"proof": dict(proof, data_processed=True)}, {"proof": {}},
                        {"project": "pam-other"}):
            with self.subTest(changes=list(changes)):
                client = self.fresh_client(project=changes.get("project", PROJECT))
                with self.assertRaises(PachError):
                    client.recover_release(changes.get("binding", binding),
                                           changes.get("packet", packet), changes.get("proof", proof))
                client.manager.assert_not_called()
        self.assertEqual(self.cluster.commands, [])

    def test_recovery_requires_exact_unclaimed_release(self):
        material = self.released()
        for state in ({}, dict(self.state, state="reserved"), dict(self.state, claims=False),
                      dict(self.state, claims=1), dict(self.state, deliveries=0),
                      dict(self.state, extra=True), dict(self.state, receipt=None),
                      dict(self.state, receipt=dict(self.receipt, reservation_id="b" * 32))):
            with self.subTest(state=state):
                client = self.fresh_client(replies=[state])
                with self.assertRaises(PachError):
                    client.recover_release(*material)
                client.manager.assert_called_once_with("inspect", material[0])
        self.assertEqual(self.cluster.commands, [])

    def test_recovery_refuses_racing_claim_or_changed_delivery(self):
        material = self.released()
        claimed = dict(self.state, state="claimed", claims=1)
        for replies in ([self.state, claimed],
                        [self.state, self.state, dict(self.reply, delivery_id="b" * 32)],
                        [self.state, self.state, self.reply, claimed]):
            client = self.fresh_client(replies=replies)
            with self.assertRaises(PachError):
                client.recover_release(*material)
            self.assertEqual(client.manager.call_count, len(replies))
            with self.assertRaises(PachError):
                client.recover_release(*material)
            with self.assertRaises(PachError):
                client.verify_and_release()

    def test_recovery_rechecks_native_evidence_before_confirming_release(self):
        material = self.released()
        commit = material[0]["input_commit"]
        for source, corruption in (
                (self.cluster.files, {"tasks@" + commit: ("/task.json", b"{}")}),
                (self.cluster.files, {"review-notes@" + commit: ("/receipt.json", b"{}")}),
                (self.cluster.job_changes, {"data_failed": "1"}),
                (self.cluster.output_changes, {"direct_provenance": []})):
            client = self.fresh_client()
            with patch.dict(source, corruption), self.assertRaises(PachError):
                client.recover_release(*material)
            self.assertTrue(all(c.args == ("inspect", material[0]) for c in client.manager.call_args_list))

    def test_release_after_verified_output_only(self):
        commit = self.submit()
        result = self.client.verify_and_release()
        self.assertEqual(result["job"], commit)
        self.assertEqual(result["output"], self.receipt)
        self.assertEqual(self.history[-2:], ["inspect", "release"])
        with self.assertRaises(PachError):
            self.client.submit(b"synthetic", lambda *args: None)
        with self.assertRaises(PachError):
            self.client.publish({})

    def test_denied_bind_prevents_put(self):
        with patch.object(self.client, "manager", return_value={"state": "denied"}):
            with self.assertRaises(PachError):
                self.client.submit(b"synthetic", lambda *args: None)
        self.assertNotIn(("put", "file"), self.cluster.commands)

    def test_no_release_after_invalid_job_or_provenance(self):
        self.submit()
        for invalid in ({"data_failed": "1"}, {"pipeline_version": "2"}, {"details": {}}):
            with self.subTest(invalid=invalid), patch.dict(self.cluster.job_changes, invalid):
                with self.assertRaises(PachError):
                    self.client.verify_and_release()
        self.cluster.output_changes["direct_provenance"] = []
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)

    def test_substitution_in_both_sources_cannot_override_prebinding(self):
        commit = self.submit()
        self.receipt.update(input_commit="a"*32)
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)

    def test_substitution_at_either_endpoint_denies_release(self):
        commit = self.submit()
        for raw in (_encode(dict(self.receipt, reservation_id="d"*32)), b"{}", _encode(self.receipt)+b"\n"):
            self.cluster.files["review-notes@" + commit] = ("/receipt.json", raw)
            with self.assertRaises(PachError):
                self.client.verify_and_release()
        self.cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(self.receipt))
        self.receipt = {}
        with self.assertRaises(PachError):
            self.client.verify_and_release()
        self.assertNotIn("release", self.history)
