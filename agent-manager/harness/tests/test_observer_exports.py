"""The two published host Consoles must reproduce the sanitized observer projection."""
import json
from pathlib import Path
import unittest

from pach_harness.console import render


class ObserverExports(unittest.TestCase):
    def test_public_observer_views(self):
        root = Path(__file__).resolve().parents[2] / "evidence"
        for verdict, profile in (("HOLD", "reviewer"), ("PASS", "peer")):
            stem = "host-" + verdict.lower()
            tree = json.loads((root / (stem + ".json")).read_bytes())
            observer = json.loads((root / (stem + "-checks.json")).read_bytes())["observer"]
            self.assertEqual(observer["profile"], profile)
            self.assertEqual(observer["project"], tree["project"])
            self.assertEqual(observer["role"], "projectViewer")
            self.assertEqual(observer["file_roles"], [])
            self.assertEqual(observer["raw_report_denied"], ["pfs", "s3"])
            self.assertIs(observer["foreign_denied"], True)
            self.assertIs(observer["revoked_denied"], True)
            self.assertEqual(observer["version"], len(tree["events"]))
            self.assertEqual(observer["after_4"], len(tree["events"]) - 4)
            expected = render(dict(tree, tenant="synthetic", version=observer["version"]), observer=True)
            expected = expected.replace("<strong>Scripted model · real Pachyderm and OpenShell</strong>",
                                        "<strong>Host-selected proposals · real Pachyderm and OpenShell</strong>", 1)
            page = (root / f"Host-{verdict}-Console.html").read_text()
            self.assertEqual(page, expected)
            self.assertIn("Host-selected proposals", page)
            for item in tree["artifacts"]:
                self.assertNotIn(item["content"].splitlines()[-1], page)
