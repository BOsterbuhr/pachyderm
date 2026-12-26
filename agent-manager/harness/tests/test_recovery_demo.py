"""Bounded restore inputs and denial checks for the local synthetic pilot."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness.dispatch_demo import save
from pach_harness.live_pach import PachError, _encode
from pach_harness.recovery_demo import _case, _revoke, run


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
