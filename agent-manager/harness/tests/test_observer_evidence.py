"""Check the unsigned grant sample against every file in the selected pilot."""
import json
from pathlib import Path
import unittest

from pach_harness import observer_access as access


class ObserverEvidenceTests(unittest.TestCase):
    def test_each_tree_file_was_denied_on_both_transports_with_a_positive_control(self):
        sample = json.loads((Path(__file__).resolve().parents[2] / "evidence/observer-access.json").read_bytes())
        self.assertTrue(sample["foreign_metadata_visible"])
        self.assertFalse(sample["cluster_permissions_checked"] or sample["write_probes_performed"]
                         or sample["dispatch_authorized"] or sample["tree_object_existence_rechecked"])
        self.assertEqual(sample["mutation_permissions_absent"], access._MUTATIONS)
        self.assertEqual(sample["project"], access._PROJECT)
        self.assertEqual([c["profile"] for c in sample["checks"]], ["reviewer", "peer"])
        expected = [dict(repo=t["repo"], path=t["path"], commit=t["commit"], pfs="forbidden", s3="forbidden")
                    for t in access._targets()]
        self.assertEqual(len(expected), 9)
        for c in sample["checks"]:
            viewer = c["profile"] == "reviewer"
            self.assertEqual(c["control"], dict(project=access.native_review.SCOPES[c["profile"]][1],
                                                 pfs="verified", s3="verified"))
            self.assertEqual(c["project"], dict(permissions=["PROJECT_LIST_REPO"] if viewer else [],
                                                 roles=["projectViewer"] if viewer else []))
            self.assertEqual(c["repos"], {repo: dict(permissions=[], roles=[]) for repo in access._REPOS})
            self.assertCountEqual(c["tree_reads"], expected)
