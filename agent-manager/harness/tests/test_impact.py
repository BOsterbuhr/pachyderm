"""Offline, synthetic scope, revision and rebuild checks."""

from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pach_harness.archive import ArchiveError, export_archive
from pach_harness.impact import Admission, ImpactIndex, Revision
from pach_harness.native_identity import Principal
from pach_harness.store import Store
from pach_harness.tree import AgentTree
from pach_harness.tree_fixture import GOAL, TreeFixture

if __package__:
    from .test_archive import pilot_fixture
else:
    from test_archive import pilot_fixture


PROJECT = "pam-archive-test"
SPEC = Revision("spec", "review-notes", "3" * 32)
SOURCE = Revision("user", "evidence-a1", "1" * 32, "/report.md")
OUTPUT = Revision("user", "review-notes", "2" * 32, "/task.json")


@unittest.skipUnless(shutil.which("openssl"), "Archive tests need OpenSSL")
class ImpactTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.key, self.pub = self.root / "signer", self.root / "trust"
        for args in (["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", self.key],
                     ["pkey", "-in", self.key, "-pubout", "-out", self.pub]):
            subprocess.run(["openssl", *args], check=True, timeout=10, capture_output=True,
                           env=dict(HOME=str(self.root), PATH=os.environ["PATH"], OPENSSL_CONF=os.devnull))
        with closing(Store(":memory:")) as store:
            self.simulation = AgentTree.create(store, GOAL, "case").run(TreeFixture())
        self.sessions = {}
        self.policy = self.root / "policy"
        self.reader = self.session("reader")
        self.manager = self.session("manager", role="manager")

    def session(self, name, tenant="team-a", project=PROJECT, role="observer"):
        credential = object()
        self.sessions[credential] = Principal(name, tenant, project, role, "robot:" + name)
        self.publish()
        return credential

    def publish(self, revoked=()):
        self.policy.write_text(json.dumps(dict(schema=1, revoked=revoked,
                                               principals=[asdict(p) for p in self.sessions.values()])))

    def case(self, owner, run, *, tenant="team-a", spec=SPEC.commit,
             output=OUTPUT.commit, incomplete=False, image=None):
        tree = pilot_fixture(dict(self.simulation, run_id=run))
        job = tree["jobs"][0]
        job.update(spec_commit=spec, id=output, input_commit=output, output_commit=output)
        if image:
            job["image"] = image
        tree["artifacts"][1].update(id=output, commit=output)
        tree["artifacts"][0]["labels"] = {"owner": "untrusted"}
        if incomplete:
            tree["sandbox_receipts"].pop()
        directory = self.root / owner
        export_archive(tree, directory, signing_key=self.key)
        digest = sha256((directory / "snapshot.json").read_bytes()).hexdigest()
        return Admission(tenant, PROJECT, owner, digest, directory, self.pub)

    def index(self, *cases):
        index = ImpactIndex(cases, policy_path=self.policy, authenticate=self.sessions.__getitem__)
        return self.enterContext(closing(index))

    def test_owner_routes_are_local_idempotent_and_rebuildable(self):
        a, b = self.case("ops", "run-2"), self.case("data", "run-1", output="4" * 32)
        unrelated = self.case("other", "run-3", spec="f" * 32, output="5" * 32)
        self.key.unlink()
        with patch("socket.socket", side_effect=AssertionError):
            idx = self.index(a, b, unrelated)
            self.assertFalse(idx.lookup(self.reader, SPEC)["withdrawn_locally"])
            receipt = idx.withdraw(self.manager, SPEC)
            self.assertTrue(receipt["withdrawn_locally"])
            self.assertEqual(list(receipt["routes"]), ["data", "ops"])
            for case, run in ((a, "run-2"), (b, "run-1")):
                item, = receipt["routes"][case.owner]
                self.assertEqual((item["run_id"], item["snapshot_sha256"]), (run, case.snapshot_sha256))
                self.assertEqual(item["job_id"], OUTPUT.commit if case == a else "4" * 32)
                self.assertEqual(item["source"]["commit"], SOURCE.commit)
                self.assertEqual(item["output"]["commit"], item["job_id"])
                self.assertNotIn("content", json.dumps(item))
            receipt["routes"].clear()
            original = idx.lookup(self.reader, SPEC)
            self.assertEqual(len(original["routes"]), 2)
            self.assertEqual(idx.withdraw(self.manager, SPEC), original)
            idx.rebuild()
            self.assertEqual(idx.lookup(self.reader, SPEC), original)
            replay = self.index(unrelated, b, a)
            self.assertEqual(replay.withdraw(self.manager, SPEC), original)

    def test_same_run_project_and_commit_cannot_cross_tenants(self):
        peer = self.session("peer", tenant="team-b")
        foreign = self.session("other", project="foreign")
        # Distinct signed snapshots with the same run, project, PFS and PPS job IDs.
        idx = self.index(self.case("ops", "same"),
                         self.case("peer-ops", "same", tenant="team-b", spec="e" * 32))
        local = idx.withdraw(self.manager, SOURCE)
        self.assertEqual(list(local["routes"]), ["ops"])
        self.assertTrue(local["withdrawn_locally"])
        other = idx.lookup(peer, SOURCE)
        self.assertEqual(list(other["routes"]), ["peer-ops"])
        self.assertFalse(other["withdrawn_locally"])
        self.assertEqual(idx.lookup(foreign, SOURCE)["routes"], {})
        self.assertEqual(idx.lookup(peer, SPEC)["routes"], {})
        miss = idx.withdraw(self.manager, replace(SPEC, commit="e" * 32))
        self.assertEqual(miss["routes"], {})
        self.assertFalse(miss["withdrawn_locally"])
        with self.assertRaises(TypeError):
            idx.lookup(peer, SPEC, tenant="team-a")

    def test_scope_revocation_and_role_checked_on_each_request(self):
        idx = self.index(self.case("ops", "run"))
        idx.lookup(self.reader, SPEC)
        self.publish(revoked=["reader", "manager"])
        for operation, session in ((idx.lookup, self.reader), (idx.withdraw, self.manager)):
            with self.assertRaisesRegex(PermissionError, "^impact_denied$"):
                operation(session, SPEC)
        self.publish()
        for operation, session in ((idx.withdraw, self.reader), (idx.lookup, self.manager),
                                   (idx.lookup, self.sessions[self.reader]), (idx.lookup, object())):
            with self.assertRaisesRegex(PermissionError, "^impact_denied$"):
                operation(session, SPEC)
        self.sessions[self.reader] = replace(self.sessions[self.reader], tenant="team-b")
        with self.assertRaises(PermissionError):
            idx.lookup(self.reader, SPEC)

    def test_exact_pinned_file_and_pipeline_references(self):
        idx = self.index(self.case("ops", "run"))
        spec = idx.lookup(self.reader, SPEC)["routes"]
        self.assertEqual(idx.lookup(self.reader, SOURCE)["routes"], spec)
        self.assertEqual(idx.lookup(self.reader, OUTPUT)["routes"], spec)
        for ref in (replace(SOURCE, repo="evidence-a2"), replace(SOURCE, path="/task.json"),
                    replace(SPEC, commit=OUTPUT.commit), replace(OUTPUT, commit=SPEC.commit)):
            self.assertEqual(idx.lookup(self.reader, ref)["routes"], {})
        for ref in (replace(OUTPUT, commit="master"), replace(SPEC, repo_type="user"),
                    replace(SOURCE, path="/../report.md"), asdict(SOURCE)):
            with self.assertRaises(ValueError):
                idx.lookup(self.reader, ref)

    def test_failed_rebuild_disables_stale_or_partial_reads(self):
        a, b = self.case("ops", "first"), self.case("other", "second", output="4" * 32)
        idx = self.index(a, b)
        receipt = idx.withdraw(self.manager, SPEC)
        path = b.directory / "snapshot.json"
        before = path.read_bytes()
        path.write_bytes(before + b" ")
        with self.assertRaises(ArchiveError):
            idx.rebuild()
        with self.assertRaises(RuntimeError):
            idx.lookup(self.reader, SPEC)
        path.write_bytes(before)
        idx.rebuild()
        self.assertEqual(idx.lookup(self.reader, SPEC), receipt)

    def test_reject_missing_coverage_substitution_and_duplicate_bindings(self):
        case = self.case("ops", "run")
        for bad in (self.case("gap", "other", incomplete=True),
                    replace(case, project="foreign"), replace(case, snapshot_sha256="0" * 64),
                    replace(case, owner="")):
            with self.assertRaises(ValueError):
                self.index(bad)
        for duplicate in (replace(case, tenant="another"), self.case("changed", "run", spec="a" * 32)):
            with self.assertRaises(sqlite3.IntegrityError):
                self.index(case, duplicate)

    def test_reject_contradictory_signed_revisions_within_one_scope(self):
        case = self.case("ops", "first")
        # Different run IDs force different output packet digests at the same file key.
        with self.assertRaisesRegex(ValueError, "Conflicting file"):
            self.index(case, self.case("other", "second"))
        with self.assertRaisesRegex(ValueError, "Conflicting pipeline"):
            self.index(case, self.case("extra", "third", output="4" * 32, image="other"))

    def test_recorded_pilot_routes_only_the_linked_report_and_job(self):
        evidence = Path(__file__).resolve().parents[2] / "evidence"
        project = "pam-live-03"
        reader = self.session("reviewer", project=project)
        idx = self.index(Admission("team-a", project, "pilot",
                                   "02c468baa55b20d96b55f6f60c46b1e21347883b13097680abe10e7a2814b6fc",
                                   evidence / "signed", evidence / "verify-public.pem"))
        spec = replace(SPEC, commit="ebf1ee1ff62f416094893178ddf56ff6")
        self.assertEqual(len(idx.lookup(reader, spec)["routes"]["pilot"]), 3)
        file = replace(SOURCE, repo="evidence-a4", commit="e68df05d54c34c7ebca2af3b2fd3d763")
        hit, = idx.lookup(reader, file)["routes"]["pilot"]
        self.assertEqual((hit["agent_id"], hit["parent_id"]), ("a4", "a1"))
        self.assertEqual(hit["job_id"], "ad28087a37954bcc896dc8848c8a3a98")
