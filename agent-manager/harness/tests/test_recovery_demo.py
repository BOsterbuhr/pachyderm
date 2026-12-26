"""Bounded restore inputs and denial checks for the local synthetic pilot."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness.dispatch_demo import save
from pach_harness.live_pach import PachError, _encode
from pach_harness.recovery_demo import _case, _drop_release, _resume_release, _revoke, run


class RecoveryDemoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = json.loads((Path(__file__).resolve().parents[2] /
                             "evidence" / "dispatch.json").read_bytes())
        self.proof = record["proof"]
        self.case = self.root / self.proof["project"]
        self.case.mkdir(mode=0o700)
        self.binding = record["binding"]
        self.packet = record["packet"]
        self.volume = dict(project=self.case.name, ledger_id="a" * 32,
                           pvc_uid="00000000-0000-0000-0000-000000000001")
        save(self.case / "volume.json", self.volume)
        save(self.case / "binding.json", dict(binding=self.binding, packet=self.packet))
        save(self.case / "release.json", self.proof)

    def test_case_is_bound_to_project_and_packet(self):
        self.assertEqual(_case(self.case), (self.volume, self.binding, self.proof))
        path = self.case / "binding.json"
        good = path.read_bytes()
        for bad in [good + b"\n", b"x" * 16385, _encode(dict(binding=self.binding, packet={})),
                    _encode(dict(binding=dict(self.binding, tenant="peer"), packet=self.packet))]:
            path.write_bytes(bad)
            with self.assertRaises(PachError):
                _case(self.case)
        path.write_bytes(good)
        target = self.case / "volume.json"
        for volume in [dict(self.volume, project="other"), dict(self.volume, ledger_id="bad"),
                       dict(self.volume, pvc_uid="invalid"), dict(self.volume, unrelated=True)]:
            target.write_bytes(_encode(volume))
            with self.assertRaises(PachError):
                _case(self.case)

    def test_invalid_restore_does_not_touch_cluster(self):
        release = self.case / "release.json"
        release.rename(self.root / "elsewhere")
        release.symlink_to(self.root / "elsewhere")
        with patch("pach_harness.dispatch_volume.PersistentCluster") as cluster:
            for name in ("../escape", "", self.case.name, "pam-d-0000000000"):
                with self.assertRaises(PachError):
                    run(self.root, name)
            cluster.assert_not_called()

    def test_missing_mode_or_existing_result_stops_before_cluster(self):
        with patch("pach_harness.dispatch_volume.PersistentCluster") as cluster:
            with self.assertRaises(PachError):
                run(self.root, resume=True, native=True)
            with self.assertRaises(PachError):
                run(self.root, self.case.name, stop_after_release=True, native=True)
            (self.case / "execution.json").symlink_to(self.root / "missing")
            with self.assertRaisesRegex(PachError, "Existing execution"):
                run(self.root, self.case.name, resume=True, native=True)
            cluster.assert_not_called()

    def test_resume_requires_native_verification_before_sandbox(self):
        module = "pach_harness.recovery_demo"
        manager, journal = Mock(), Mock()
        with patch(module + ".RegistrationPach") as pach, patch(module + "._sandbox") as sandbox, \
                patch(module + ".execute") as step:
            check = pach.return_value.recover_release
            check.return_value = dict(self.proof, job="wrong")
            with self.assertRaises(PachError):
                _resume_release(self.case, manager, self.binding, self.proof, journal)
            sandbox.assert_not_called()
            step.assert_not_called()
            journal.record.assert_not_called()
            check.return_value = self.proof
            _resume_release(self.case, manager, self.binding, self.proof, journal)
            check.assert_called_with(self.binding, self.packet, self.proof)
            sandbox.assert_called_once_with(self.root, self.binding["attempt_id"])
            step.assert_called_once_with(manager, sandbox.return_value, self.binding, self.proof)
            journal.record.assert_called_once_with(self.binding, self.proof, step.return_value)

    def test_rebuild_release_only_from_a_fully_verified_intent(self):
        release = self.case / "release.json"
        release.unlink()
        intent = self.proof.copy()
        delivery = intent.pop("delivery_id")
        manager = Mock(return_value=dict(state="released", delivery_id=delivery))
        pach = Mock(manager=manager)

        def release_once(*, before_release):
            before_release(intent)
            self.assertEqual(_case(self.case, allow_intent=True), (self.volume, self.binding, intent))
            pach.manager("release", {})

        pach.verify_and_release.side_effect = release_once
        _drop_release(pach, self.case)
        self.assertIs(pach.manager, manager)
        manager.assert_called_once_with("release", {})
        with self.assertRaises(PachError):
            _case(self.case)
        # Never use a fallback to bypass a malformed release.
        release.write_text("{}")
        with self.assertRaises(PachError):
            _case(self.case, allow_intent=True)
        release.unlink()
        module = "pach_harness.recovery_demo"
        with patch(module + ".RegistrationPach") as client, patch(module + "._sandbox"), \
                patch(module + ".execute") as step:
            journal = Mock()
            client.return_value.recover_release.return_value = self.proof
            step.side_effect = lambda *_: self.assertEqual(_case(self.case)[2], self.proof)
            self.assertEqual(_resume_release(self.case, manager, self.binding, intent, journal), self.proof)
            client.return_value.recover_release.assert_called_once_with(
                self.binding, self.packet, intent, unconfirmed=True)
            step.assert_called_once()

    def test_revoke_waits_for_denial_and_checks_manager(self):
        policy = dict(schema=1, principals=[dict(role="observer", sha256="a"), dict(role="manager", sha256="b")])
        cluster, manager, observer = Mock(), Mock(), Mock()
        clients = dict(manager=manager, observer=observer)
        observer.side_effect = [{}, PachError("inspect rejected (403)")]
        with patch("pach_harness.recovery_demo.time.sleep"):
            _revoke(cluster, policy, clients, self.binding, "a")
        cluster.update_policy.assert_called_once_with(dict(schema=1, principals=policy["principals"][1:]))
        manager.assert_called_once_with("inspect", self.binding)
        observer.side_effect = PachError("connection lost")
        with self.assertRaisesRegex(PachError, "connection lost"):
            _revoke(cluster, policy, clients, self.binding, "a")
        with self.assertRaisesRegex(PachError, "unconfirmed"):
            _revoke(cluster, policy, clients, self.binding, "a", timeout=0)
        observer.side_effect = PachError("inspect rejected (403)")
        manager.side_effect = PachError("also denied")
        with self.assertRaisesRegex(PachError, "also denied"):
            _revoke(cluster, policy, clients, self.binding, "a")
