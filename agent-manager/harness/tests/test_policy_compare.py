"""Exercise candidate restrictions on signed synthetic histories, entirely offline."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.archive import export_archive
from pach_harness.policy_compare import compare_archive, main

EVIDENCE = Path(__file__).resolve().parents[2] / "evidence"
PIN = "02c468baa55b20d96b55f6f60c46b1e21347883b13097680abe10e7a2814b6fc"
POLICY = "d6e903e9ac56adab8a467122f18a5b95ad3ed2682893c8d512e865cf0a37ea34"


class PolicyComparisonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bundle = self.root / "case"
        shutil.copytree(EVIDENCE / "signed", self.bundle)
        self.key = EVIDENCE / "verify-public.pem"
        self.candidate = self.root / "candidate.json"
        self.policy()

    def policy(self, **overrides):
        p = dict(format="pam-event-restrictions/v1", require_policy_sha256=POLICY,
                 deny_tools=[], max_depth=3, max_turns=210)
        self.candidate.write_text(json.dumps(p | overrides))

    def compare(self, pin=PIN):
        return compare_archive(self.bundle, trusted_key=self.key,
                               snapshot_sha256=pin, candidate=self.candidate)

    def cli(self):
        out = StringIO()
        with redirect_stdout(out):
            code = main([str(self.bundle), "--trusted-key", str(self.key),
                         "--snapshot-sha256", PIN, "--candidate", str(self.candidate)])
        return code, json.loads(out.getvalue())

    def test_exact_history_only_runs_offline_signature_verification(self):
        def contents():
            return {p.name: p.read_bytes() for p in self.bundle.iterdir()}
        before = contents()
        with (patch("socket.socket", side_effect=AssertionError("network")),
              patch("subprocess.run", wraps=subprocess.run) as run):
            code, result = self.cli()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(Path(command[0]).name, "openssl")
        self.assertEqual(command[1:4], ["dgst", "-sha256", "-verify"])
        self.assertEqual(code, 0)
        self.assertEqual(result["events_checked"], 26)
        self.assertEqual(result["recorded_policy_sha256"], POLICY)
        self.assertEqual(result["snapshot_sha256"], PIN)
        self.assertEqual(result["candidate_sha256"], sha256(self.candidate.read_bytes()).hexdigest())
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["target_effect"], "unknown")
        self.assertEqual(contents(), before)

    def test_multiple_constraints_are_deterministic_and_exclude_private_payloads(self):
        self.policy(deny_tools=["pps_run"], max_depth=1, max_turns=22)
        result = self.compare()
        self.assertEqual(self.compare(), result)
        self.assertEqual([r["seq"] for r in result["differences"]],
                         [2, 3, 5, 7, 10, 15, 23, 24, 25, 26])
        self.assertEqual(result["differences"][0]["reasons"], ["depth"])
        self.assertEqual(result["differences"][6],
                         dict(seq=23, agent_id="a1", recorded_tool="pps_run",
                              candidate="would_block", reasons=["tool", "turn_budget"]))
        self.assertNotIn("CHG-1842", json.dumps(result))
        self.assertEqual(sha256((self.bundle / "snapshot.json").read_bytes()).hexdigest(), PIN)

    def test_replaced_sandbox_policy_marks_every_event(self):
        self.policy(require_policy_sha256="0" * 64)
        rows = self.compare()["differences"]
        self.assertEqual(len(rows), 26)
        self.assertTrue(all(r["reasons"] == ["sandbox_policy"] for r in rows))

    def test_invalid_or_active_content_cannot_be_a_candidate(self):
        for overrides in ({"max_depth": True}, {"max_depth": -1}, {"max_turns": 211},
                          {"deny_tools": ["pfs_put", "pfs_put"]}, {"deny_tools": ["shell"]},
                          {"require_policy_sha256": "latest"}, {"execute": "private-value"}):
            with self.subTest(overrides=overrides):
                self.policy(**overrides)
                code, result = self.cli()
                self.assertEqual(code, 2)
                self.assertEqual(result["status"], "blocked")
                self.assertNotIn("private-value", json.dumps(result))
                self.assertNotIn("differences", result)
        self.policy()
        self.candidate.write_text('{"max_depth":0,' + self.candidate.read_text()[1:])
        with self.assertRaises(ValueError):
            self.compare()
        self.candidate.unlink()
        self.candidate.symlink_to(self.bundle / "snapshot.json")
        with self.assertRaises(OSError):
            self.compare()

    def test_different_run_pin_and_tampered_history_block(self):
        with self.assertRaises(ValueError):
            self.compare("0" * 64)
        snapshot = self.bundle / "snapshot.json"
        snapshot.write_bytes(snapshot.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            self.compare(sha256(snapshot.read_bytes()).hexdigest())
        (self.bundle / "manifest.sig").unlink()
        self.assertEqual(self.cli()[0], 2)

    def test_signature_alone_cannot_cover_gaps_or_floating_images(self):
        signer = self.root / "signer"
        self.key = self.root / "test.pub"
        for args in (["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", signer],
                     ["pkey", "-in", signer, "-pubout", "-out", self.key]):
            subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=10,
                           env=dict(HOME=str(self.root), PATH=os.environ["PATH"],
                                    OPENSSL_CONF=os.devnull))
        source = self.bundle / "snapshot.json"
        for variant in ("missing", "floating", "revision"):
            with self.subTest(variant=variant):
                tree = json.loads(source.read_bytes())
                if variant == "missing":
                    tree["sandbox_receipts"].pop()
                elif variant == "floating":
                    for job in tree["jobs"]:
                        job["image"] = "busybox:latest"
                else:
                    tree["sandbox_receipts"][0]["revision"] += 1
                self.bundle = self.root / variant
                export_archive(tree, self.bundle, signing_key=signer)
                pin = sha256((self.bundle / "snapshot.json").read_bytes()).hexdigest()
                with self.assertRaises(ValueError):
                    self.compare(pin)
