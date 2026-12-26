"""Offline verification across native registration, one claim and OpenShell disposal."""

import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness import live_shell
from pach_harness.broker_step import TASK, execute
from pach_harness.dispatch_pach import PYTHON_IMAGE, RegistrationPach
from pach_harness.live_pach import PachError, _encode, _sha

if __package__:
    from .test_live_pach import Cluster, PROJECT
    from .test_live_shell import Gateway
else:
    from test_live_pach import Cluster, PROJECT
    from test_live_shell import Gateway


DELIVERY = "f" * 32
EXPECTED = {"decision": "HOLD", "shortfall_m": 100}


class BrokerStepTests(unittest.TestCase):
    def setUp(self):
        cluster = Cluster()
        manager = Mock()
        client = RegistrationPach(project=PROJECT, manager=manager, pachctl="pachctl")
        client._cmd = cluster
        client.provision()
        manager.return_value = {"state": "bound"}
        commit = client.submit(TASK, lambda binding, packet: None)
        self.binding = client.dispatch
        receipt = dict(self.binding, reservation_id="e" * 32)
        cluster.job_changes["details"] = {
            "input": {"pfs": dict(project=PROJECT, repo="tasks", repo_type="user", name="tasks",
                                  branch="master", glob="/task.json", commit=commit)},
            "transform": client._job_transform(),
        }
        cluster.files["review-notes@" + commit] = ("/receipt.json", _encode(receipt))
        manager.side_effect = [{"receipt": receipt}, {"state": "released", "delivery_id": DELIVERY}]
        self.proof = client.verify_and_release()
        self.claim_body = dict(binding=self.binding, reservation_id=receipt["reservation_id"],
                               delivery_id=DELIVERY)
        self.claim = Mock(return_value={"delivery_id": DELIVERY, "claimed": True})
        self.shell = Mock()

    def test_real_adapter_with_offline_gateway_and_replay(self):
        self.assertEqual(TASK, b'{"cpu_per_replica_m":250,"current_replicas":3,'
                               b'"free_m":400,"target_replicas":5}')
        home = self.enterContext(tempfile.TemporaryDirectory())
        shell = live_shell.LiveOpenShell(cli=sys.executable, home=home,
                                         gateway="pam-pilot", image=PYTHON_IMAGE)
        fake = Gateway()
        shell._call = fake
        fake.exec_result = _encode(EXPECTED)
        self.claim.side_effect = [dict(delivery_id=DELIVERY, claimed=value) for value in (True, False)]
        with patch.object(live_shell.time, "sleep"):
            outcome = execute(self.claim, shell, self.binding, self.proof)
        self.claim.assert_called_once_with("claim", self.claim_body)
        self.assertEqual(outcome, dict(delivery_id=DELIVERY, sandbox_id="opaque-1", deleted=True,
                                       policy_sha256=_sha(_encode(fake.policy)), result=EXPECTED))
        self.assertIsNone(fake.item)
        self.assertEqual(_encode(fake.request["payload"]), TASK)
        # Exercise the exact application source sent to the guest with synthetic stdin.
        step = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", fake.request["source"]],
                              input=TASK, capture_output=True, check=True, timeout=5, env={})
        self.assertEqual(json.loads(step.stdout), EXPECTED)
        with self.assertRaises(PachError):
            execute(self.claim, shell, self.binding, self.proof)
        self.assertEqual(fake.operations().count("sandbox create"), 1)

    def test_tampering_before_claim(self):
        def reject(binding, proof):
            with self.assertRaises(PachError):
                execute(self.claim, self.shell, binding, proof)

        for field, value in (("tenant", "other"), ("project", "pam-other"), ("schema", True),
                             ("input_commit", "b"*32), ("spec_commit", "b"*32),
                             ("dispatch_id", "b"*32), ("attempt_id", "b"*32),
                             ("packet_sha256", _sha(TASK)), ("extra", "unexpected")):
            with self.subTest(binding=field):
                reject({**self.binding, field: value}, self.proof)
        for field, value in (("project", "pam-other"), ("delivery_id", ""), ("job", "b"*32),
                             ("commit", "b"*32), ("output_commit", "b"*32),
                             ("spec_commit", "b"*32), ("output_path", "/other.json"),
                             ("pipeline_version", True), ("image", "other"),
                             ("sha256", "0"*64), ("data_processed", 0), ("output", {})):
            with self.subTest(proof=field):
                reject(self.binding, {**self.proof, field: value})
        receipt = dict(self.proof["output"], tenant="other")
        reject(self.binding, dict(self.proof, output=receipt, sha256=_sha(_encode(receipt))))
        receipt = dict(self.proof["output"], reservation_id="")
        reject(self.binding, dict(self.proof, output=receipt, sha256=_sha(_encode(receipt))))
        self.claim.assert_not_called()
        self.shell.run.assert_not_called()

    def test_manager_rejects_substituted_reservation_or_delivery_before_launch(self):
        def bound_claim(action, body):
            self.assertEqual(action, "claim")
            if body != self.claim_body:
                raise PachError("Claim does not match release")
            return {"claimed": True, "delivery_id": DELIVERY}

        other = "b" * 32
        receipt = dict(self.proof["output"], reservation_id=other)
        cases = {
            "reservation_id": dict(self.proof, output=receipt, sha256=_sha(_encode(receipt))),
            "delivery_id": dict(self.proof, delivery_id=other),
        }
        for field, proof in cases.items():
            with self.subTest(field=field):
                manager = Mock(side_effect=bound_claim)
                with self.assertRaisesRegex(PachError, "Claim does not match release"):
                    execute(manager, self.shell, self.binding, proof)
                manager.assert_called_once_with("claim", {**self.claim_body, field: other})
                self.shell.run.assert_not_called()

    def test_consistent_packet_and_receipt_for_the_wrong_task(self):
        packet = {key: self.binding[key] for key in
                  ("schema", "tenant", "project", "dispatch_id", "attempt_id")}
        packet["task_sha256"] = _sha(b'{"free_m":9999}')
        binding = dict(self.binding, packet_sha256=_sha(_encode(packet)))
        receipt = dict(binding, reservation_id=self.proof["output"]["reservation_id"])
        proof = dict(self.proof, output=receipt, sha256=_sha(_encode(receipt)))
        with self.assertRaises(PachError):
            execute(self.claim, self.shell, binding, proof)
        self.claim.assert_not_called()
        self.shell.run.assert_not_called()

    def test_uncertain_or_denied_claim_never_runs(self):
        for claim in ({}, {"claimed": 1, "delivery_id": DELIVERY},
                      {"claimed": True, "delivery_id": "b"*32},
                      {"claimed": True, "delivery_id": DELIVERY, "error": "unknown"}):
            with self.subTest(claim=claim), self.assertRaises(PachError):
                execute(Mock(return_value=claim), self.shell, self.binding, self.proof)
        self.claim.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            execute(self.claim, self.shell, self.binding, self.proof)
        self.claim.assert_called_once()
        self.shell.run.assert_not_called()

    def test_ambiguous_execution_never_retries(self):
        self.shell.run.side_effect = live_shell.LiveShellError("unconfirmed deletion")
        with self.assertRaises(live_shell.LiveShellError):
            execute(self.claim, self.shell, self.binding, self.proof)
        self.claim.assert_called_once()
        self.shell.run.assert_called_once()

    def test_reject_uncertain_disposal_and_substituted_result(self):
        for field, value in (("deleted", False), ("deleted", 1), ("sandbox_id", ""),
                             ("policy_sha256", "0"*64), ("step_sha256", "0"*64),
                             ("result", dict(EXPECTED, shortfall_m=100.0)),
                             ("result", dict(EXPECTED, decision="PASS")),
                             ("result", dict(EXPECTED, action="attempt deployment"))):
            def altered(**request):
                receipt = dict(sandbox_id="opaque-1", deleted=True,
                               policy_sha256=_sha(_encode(live_shell._POLICY)),
                               step_sha256=_sha(_encode(request)), result=EXPECTED)
                return {**receipt, field: value}

            self.shell.run.side_effect = altered
            with self.subTest(field=field, value=value), self.assertRaises(PachError):
                execute(self.claim, self.shell, self.binding, self.proof)
