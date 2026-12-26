"""Consistency checks on the unsigned local authentication and execution samples."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from pach_harness import native_dispatch, native_review
from pach_harness.archive import _review
from pach_harness.broker_step import _verify
from pach_harness.dispatch_review import project_state
from pach_harness.live_pach import _sha
from pach_harness.live_shell import _POLICY, _encode as encode_policy

EVIDENCE = Path(__file__).resolve().parents[2] / "evidence"


class NativeEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.record = json.loads((EVIDENCE / "native-auth.json").read_bytes())
        cls.tree = json.loads((EVIDENCE / "native-tree.json").read_bytes())

    def test_oidc_both_directions_and_release_boundary(self):
        users = self.record["reviewers"]
        self.assertEqual(users["issuer"], native_review.local_provider.ISSUER)
        self.assertEqual(users["client"], "pam-pachd")
        self.assertTrue(users["verified_email_required"])
        self.assertTrue(users["foreign_metadata_visible"])
        self.assertFalse(users["external_actions_enabled"])
        self.assertEqual(users["checks"], [
            dict(project=project, tenant=tenant, reviewer=name, fixture_events=22,
                 foreign_denied=["pfs", "s3", "tree"], own_receipt=["pfs", "s3"],
                 policy_revocation_denied=True)
            for name, (tenant, project) in native_review.SCOPES.items()])
        isolation = self.record["isolation"]
        self.assertEqual(isolation["decision"], "hold")
        self.assertEqual(isolation["pilot_exposure"]["anonymous_whoami"], "rejected")
        self.assertFalse(isolation["production_authorized"] or isolation["stage_authorized"])
        self.assertEqual(isolation["network_policy"]["cleanup"], "confirmed")
        self.assertTrue(all(self.record["restart"].values()))
        self.assertEqual(self.record["release"], "hold")

    def test_native_file_matrix(self):
        audit = self.record["robot_probe"]
        self.assertTrue(audit["anonymous_rejected"] and audit["native_auth"])
        self.assertFalse(audit["dispatch_authorized"] or audit["user_oidc_verified"])
        self.assertCountEqual([(c["project"], c["repo"]) for c in audit["checks"]],
                              [(p, r) for p in ("pam-live-02", "pam-live-03")
                               for r in ("evidence-a4", "evidence-a6")])
        self.assertEqual(len({c["commit"] for c in audit["checks"]}), 4)
        for row in audit["checks"]:
            self.assertRegex(row["commit"], r"^[a-f0-9]{32}$")
            self.assertTrue(row["grant_removed"] and row["session_revoked"])
            for interface in ("pfs", "s3"):
                self.assertEqual(row[interface], dict(own="verified", sibling="forbidden", foreign="forbidden"))

    def test_recovery_distinct_and_complete(self):
        case = self.record["dispatch"]
        binding, reservation, delivery = _verify(case["binding"], case["proof"])
        state = case["readback"]
        execution = state["execution"]
        self.assertEqual(execution["delivery_id"], delivery)
        self.assertTrue(execution["deleted"])
        self.assertEqual(execution["policy_sha256"], _sha(encode_policy(_POLICY)))
        self.assertEqual(execution["result"], dict(decision="HOLD", shortfall_m=100))
        claimed = dict(state="claimed", receipt=dict(binding, reservation_id=reservation),
                       reservations=1, deliveries=1, claims=1)
        self.assertEqual(state, dict(claimed, state="completed", execution=execution))
        self.assertEqual(project_state(lambda *_: claimed, binding), case["pending"])
        self.assertEqual(project_state(lambda *_: state, binding), case["review"])
        self.assertEqual(len(set(case["pod_uid_sha256"])), 3)
        for previous in json.loads((EVIDENCE / "recovery.json").read_bytes()).values():
            self.assertNotEqual(previous["proof"]["job"], case["proof"]["job"])
            self.assertNotEqual(previous["readback"]["execution"]["sandbox_id"], execution["sandbox_id"])

    def test_resume_after_lost_release_response(self):
        case = self.record["lost_release_reply"]
        binding, reservation, delivery = _verify(case["binding"], case["proof"])
        state = case["readback"]
        self.assertEqual(state["receipt"], dict(binding, reservation_id=reservation))
        self.assertEqual(state["state"], "completed")
        self.assertEqual([state[k] for k in ("reservations", "deliveries", "claims")], [1, 1, 1])
        self.assertEqual(state["execution"]["delivery_id"], delivery)
        self.assertTrue(state["execution"]["deleted"])
        self.assertEqual(state["execution"]["result"], dict(decision="HOLD", shortfall_m=100))
        self.assertNotEqual(delivery, self.record["dispatch"]["proof"]["delivery_id"])

    def test_live_tree_and_digest_comparison(self):
        s = self.tree
        self.assertEqual(s["mode"], "live-pilot")
        self.assertEqual(_review(s)["gaps"], [])
        self.assertEqual(len(s["agents"]), 6)
        self.assertEqual(len(s["events"]), 26)
        self.assertEqual(len({r["sandbox_id"] for r in s["sandbox_receipts"] if r["deleted"]}), 26)
        for name, project in [("original_readback", "pam-live-03"), ("native_tree_readback", s["project"])]:
            self.assertEqual(self.record[name], dict(project=project, reports=3, jobs=3, matched=True,
                                                    session_revoked=True))
        reports = [r for r in s["artifacts"] if r["path"] == "/report.md"]
        bindings = {r["commit"]: (r["repo"], r["agent_id"], r["digest"]) for r in reports}
        bindings.update({j["id"]: ("tasks", j["agent_id"], j["sha256"]) for j in s["jobs"]})
        observed = dict(project=s["project"], run_id=s["run_id"], spec_commit=s["jobs"][0]["spec_commit"],
                        verified_reports=[r["commit"] for r in reports],
                        verified_jobs=[j["id"] for j in s["jobs"]], verified_bindings=bindings)
        native_dispatch._compare(s, observed)
        for row in bindings:
            changed = deepcopy(observed)
            changed["verified_bindings"][row] = (*bindings[row][:2], "0" * 64)
            with self.assertRaisesRegex(native_dispatch.Blocked, "digest_mismatch"):
                native_dispatch._compare(s, changed)
