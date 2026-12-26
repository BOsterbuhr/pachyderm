"""Reconcile published service observations with scoped public event fields."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from pach_harness import view_probe as probe
from pach_harness.view_service import _events


class ViewProof(unittest.TestCase):
    def test_queries_match_the_scoped_snapshots(self):
        root = Path(__file__).resolve().parents[2] / "evidence"
        report = json.loads((root / "view-service.json").read_bytes())
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["target_effect"], "unknown")
        self.assertTrue(report["no_store"])
        self.assertEqual(set(report["denied"]), {"unknown_certificate", "foreign_native_profile",
                         "assigned_project_override", "profile_override", "post", "revoked_cursor",
                         "revoked_search"})
        for row, name in zip(report["observations"], ("hold", "pass"), strict=True):
            tree = json.loads((root / f"host-{name}.json").read_bytes())
            self.assertEqual(row["project"], tree["project"])
            self.assertEqual(row["events"], len(tree["events"]))
            self.assertEqual(row["after_four"], len(tree["events"][4:]))
            events = json.loads(_events(dict(tree, version=len(tree["events"])), 0, "capacity"))
            self.assertEqual(row["capacity_hits"], [e["seq"] for e in events["events"]])

    def test_denial_must_have_a_generic_body_and_no_store(self):
        with patch.object(probe.ssl, "SSLContext"), patch.object(probe, "HTTPSConnection") as http:
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.getheader.return_value = "private, no-store"
            response.status = 403
            response.read.return_value = probe.view_service._DENIED
            probe._get(Path("."), 1, "peer", "/", forbidden=True)
            for code, data, cache in [(403, b"unsafe", "private, no-store"),
                                      (200, probe.view_service._DENIED, "private, no-store"),
                                      (403, probe.view_service._DENIED, "public")]:
                response.status, response.read.return_value, response.getheader.return_value = code, data, cache
                with self.assertRaises(probe.pach_auth.Blocked):
                    probe._get(Path("."), 1, "peer", "/", forbidden=True)
