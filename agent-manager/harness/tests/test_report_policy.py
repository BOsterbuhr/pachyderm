"""Only fixed templates and bounded whole numbers enter public report bytes."""
import unittest

from pach_harness.child_probe import _REPORTS
from pach_harness.report_policy import prepare_report, validate_report


class ReportPolicyTests(unittest.TestCase):
    def test_original_receipts_and_one_byte_overage(self):
        self.assertEqual(prepare_report(dict(additional_replicas=2, cpu_per_replica_m=250)), _REPORTS["a4"])
        self.assertEqual(prepare_report(dict(free_m=400)), _REPORTS["a6"])
        self.assertEqual(len(prepare_report(dict(free_m=1000))), len(_REPORTS["a6"]) + 1)

    def test_derive_total_and_drop_the_entire_note(self):
        fields = dict(additional_replicas=16, cpu_per_replica_m=2000, private_note="Bearer synthetic")
        result = prepare_report(fields)
        self.assertEqual(result, b"Capacity: 16 requested replicas at 2000m each need 32000m.\n")
        self.assertEqual(result, prepare_report(dict(reversed(list(fields.items())))))
        self.assertEqual(prepare_report(dict(additional_replicas=1, cpu_per_replica_m=50)),
                         b"Capacity: one requested replica at 50m each needs 50m.\n")
        self.assertEqual(prepare_report(dict(free_m=0)), b"Inventory: the example project has 0m free.\n")
        self.assertEqual(prepare_report(dict(quota_m=8000)), "Synthetic quota report · 8000m\n".encode())
        with self.assertRaisesRegex(ValueError, "^invalid_report$"):
            validate_report(result.replace(b"32000m", b"32001m"))

    def test_closed_schema_values_and_types(self):
        for fields in (None, [], {}, {"private_note": "standalone"}, {"quota_m": True},
                       {"quota_m": 400.0}, {"quota_m": "400"}, {"free_m": 8001},
                       {"free_m": 401}, {"free_m": -25}, {"quota_m": 400, "free_m": 400},
                       {"free_m": 1000, "path": "/report.md"}, {"free_m": 400, "private_note": {}},
                       {"free_m": 400, "private_note": "n" * 4097}, {"free_m": 400, 0: "bad"},
                       {"additional_replicas": 2}, {"additional_replicas": 17, "cpu_per_replica_m": 50},
                       {"additional_replicas": 2, "cpu_per_replica_m": 0},
                       {"additional_replicas": 2, "cpu_per_replica_m": 49},
                       {"additional_replicas": 2, "cpu_per_replica_m": 250, "total_m": 500}):
            with self.assertRaisesRegex(ValueError, "^invalid_report$"):
                prepare_report(fields)
