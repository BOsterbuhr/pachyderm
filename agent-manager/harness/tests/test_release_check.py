"""B34 reads the actual backlog, never an approval record or cluster."""
from contextlib import redirect_stdout
import csv
import io
import json
import unittest
from unittest.mock import patch

from pach_harness import release_check


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        text = release_check._TRACKER.read_text(encoding="utf-8-sig")
        self.rows = list(csv.reader(io.StringIO(text)))

    def invoke(self, expected=1):
        tracker = io.StringIO()
        csv.writer(tracker).writerows(self.rows)
        with patch.object(release_check, "_TRACKER") as path, redirect_stdout(io.StringIO()) as out:
            path.read_text.return_value = tracker.getvalue()
            self.assertEqual(release_check.main([]), expected)
        report = json.loads(out.getvalue())
        self.assertEqual(report["decision"], "hold")
        self.assertTrue(report["separate_production_decision_required"])
        self.assertFalse(report["stage_authorized"] or report["production_authorized"])
        if expected == 1:
            self.assertEqual(report["reason"], "invalid_tracker")
        return report

    def test_actual_backlog_and_dependency_closure(self):
        result = release_check.check()
        self.assertEqual(result, release_check.check())
        self.assertEqual(result["tracker_rows"], 41)
        self.assertEqual(sum(result["status_counts"].values()), 41)
        self.assertEqual(result["b34_prerequisites"],
                         [f"B{i:02d}" for i in range(1, 31)] + [f"M{i:02d}" for i in range(1, 7)])
        self.assertEqual(self.invoke(2), result)

    def test_uniform_pilot_verification_cannot_authorize_or_clear_operational_gaps(self):
        for row in self.rows[1:]:
            row[self.rows[0].index("Status")] = "Pilot verified"
        result = self.invoke(2)
        self.assertEqual(result["blocked_or_queued_prerequisites"], [])
        self.assertEqual(set(result["unverified_by_tracker"]), {
            "support", "load", "data_region", "key_rotation", "on_call", "rollback_and_failure_exercises"})

    def test_missing_duplicate_foreign_and_malformed_rows(self):
        original = self.rows.pop()
        self.invoke()
        for row in (self.rows[1], ["B99", *original[1:]], original[:-1], original + ["extra"]):
            self.rows.append(row)
            self.invoke()
            self.rows.pop()
        self.rows.append(original)
        self.rows[0][1] = "ID"
        self.invoke()

    def test_no_skipped_recovery_rewritten_edges_or_decisions(self):
        for ticket, column, replacement in (
            ("B34", "Requires", "-"), ("B30", "Requires", "B29"),
            ("B22", "Requires", "B34"), ("B02", "Requires", "B01 B01"),
            ("B34", "Acceptance criteria", "none"), ("B34", "Status", "Approved"),
        ):
            with self.subTest(ticket=ticket, column=column):
                row = next(row for row in self.rows if row[0] == ticket)
                index = self.rows[0].index(column)
                original, row[index] = row[index], replacement
                self.invoke()
                row[index] = original

    def test_missing_tracker_stays_on_hold_and_redacts_path(self):
        with patch.object(release_check, "_TRACKER") as path, redirect_stdout(io.StringIO()) as out:
            path.read_text.side_effect = OSError("private path")
            self.assertEqual(release_check.main([]), 1)
        self.assertNotIn("private path", out.getvalue())
        self.assertFalse(json.loads(out.getvalue())["production_authorized"])
