"""Check independent native PPS timestamps against the ordinary control's receipts."""
from datetime import datetime
import calendar
import json
from pathlib import Path
import unittest

from pach_harness.live_pach import _encode, _sha
from pach_harness.pilot import TRANSFORM


def nanos(utc):
    whole, fractional = utc.removesuffix("Z").split(".")
    assert utc.endswith("Z") and fractional.isdigit() and len(fractional) <= 9
    return (calendar.timegm(datetime.fromisoformat(whole).timetuple()) * 10**9
            + int(fractional.ljust(9, "0")))


class CoexistenceEvidence(unittest.TestCase):
    def test_paired_control(self):
        record = Path(__file__).resolve().parents[2] / "evidence" / "coexistence.json"
        pair = json.loads(record.read_bytes())
        control, host = pair["control"], pair["host"]
        self.assertTrue(pair["same_operator"] and pair["stopped_both"])
        self.assertEqual(pair["model_provenance"], "unverified")
        self.assertFalse(control["independent_owner"])
        self.assertEqual(control["decision"], "HOLD")
        self.assertEqual(control["status"], "samples_verified")
        self.assertNotEqual(control["project"], host["project"])
        self.assertTrue(host["matched"] and host["session_revoked"] and control["session_revoked"])
        self.assertEqual(host["status"], "verified")
        before, during, after = receipts = control["receipts"]
        self.assertEqual(len({r["job"] for r in receipts}), 3)
        self.assertEqual(len({r["grants_sha256"] for r in receipts}), 1)
        self.assertNotEqual(before["spec_commit"], host["spec_commit"])
        for row, name in zip(receipts, ("before", "during", "after"), strict=True):
            self.assertEqual(row["phase"], name)
            self.assertEqual(row["project"], control["project"])
            self.assertEqual(row["spec_commit"], before["spec_commit"])
            self.assertEqual(row["pipeline_version"], 1)
            self.assertEqual(row["image"], TRANSFORM)
            self.assertEqual(row["job"], row["output_commit"])
            self.assertEqual(row["job"], row["input_commit"])
            self.assertEqual(row["data_total"], 1)
            self.assertEqual(row["data_processed"], 1)
            self.assertEqual(row["sha256"], _sha(_encode(dict(schema=1, project=row["project"], phase=name))))
            self.assertLess(row["elapsed_ms"], row["deadline_seconds"] * 1000)
        self.assertLess(datetime.fromisoformat(before["job_finished_utc"]),
                        datetime.fromisoformat(pair["host_first_event"]))
        self.assertLess(datetime.fromisoformat(pair["host_last_event"]),
                        datetime.fromisoformat(after["submitted_utc"]))
        job, = host["job_times"]
        self.assertNotIn(job["job"], {r["job"] for r in receipts})
        start = max(nanos(r["job_started_utc"]) for r in (during, job))
        stop = min(nanos(r["job_finished_utc"]) for r in (during, job))
        self.assertGreater(stop, start)
        self.assertEqual(stop - start, pair["overlap_ns"])
