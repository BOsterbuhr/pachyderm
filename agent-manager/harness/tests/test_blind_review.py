"""Synthetic M06 checks. No timing here represents a human measurement."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from html import unescape
from io import StringIO
import json
from pathlib import Path
import re
import tempfile
import unittest

from pach_harness import blind_review as trial


SEED = "12" * 32


def submissions(seed=SEED, ui_ms=10000):
    pair = []
    for slot, cases in trial._plan(seed).items():
        rows = [dict(code=c["code"], values=c["expected"].copy(),
                     ms=ui_ms if c["view"] == "console" else 20000) for c in cases]
        pair.append(dict(slot=slot, answers=rows))
    return pair


def packet(source):
    return json.loads(re.search(r'id="packet">(.*?)</script>', source).group(1))


class BlindReviewTests(unittest.TestCase):
    def test_shuffled_counterbalanced_and_reproducible(self):
        plan = trial._plan(SEED)
        self.assertEqual(plan, trial._plan(SEED))
        self.assertNotEqual(plan, trial._plan("24" * 32))
        codes = {}
        for slot, cases in plan.items():
            codes[slot] = [c["code"] for c in cases]
            self.assertEqual(len(cases), 20)
            self.assertEqual(len(set(codes[slot])), 20)
            for view in ("logs", "console"):
                arm = [c["expected"] for c in cases if c["view"] == view]
                self.assertEqual(len(arm), 10)
                self.assertEqual(sum(v[1] == "unavailable" for v in arm), 2)
                self.assertCountEqual([v[-1] for v in arm], ["wait"]*2 + ["hold"]*4 + ["review"]*4)
        self.assertNotEqual(codes["A"], codes["B"])
        self.assertCountEqual(codes["A"], codes["B"])
        for code in codes["A"]:
            a, b = [next(c for c in cases if c["code"] == code) for cases in plan.values()]
            self.assertNotEqual(a["view"], b["view"])
            self.assertEqual(a["snapshot"], b["snapshot"])

    def test_identical_source_data_in_logs_and_existing_console_without_key(self):
        for slot, cases in trial._plan(SEED).items():
            page = trial._packet(slot, cases)
            self.assertNotIn(SEED, page)
            self.assertNotIn('"expected"', page)
            self.assertNotIn("console_targets_met", page)
            data = packet(page)
            self.assertEqual(data["slot"], slot)
            self.assertEqual(len(data["tasks"]), 20)
            for task, case in zip(data["tasks"], cases):
                self.assertEqual(set(task), {"code", "question", "options", "page"})
                body = task["page"]
                if case["view"] == "console":
                    self.assertIn("Local simulation", body)
                    self.assertIn("Observer scope", body)
                    self.assertNotIn("Live pilot", body)
                    snap = json.loads(re.search(r'id="snapshot">(.*?)</script>', body).group(1))
                else:
                    raw = unescape(re.search(r"<pre[^>]*>(.*?)</pre>", body, re.S).group(1))
                    records = [json.loads(line) for line in raw.splitlines()]
                    snap = dict(records[0], agents=[], events=[], artifacts=[], jobs=[])
                    for event in records[1:]:
                        snap[event.pop("stream")].append(event)
                self.assertEqual(snap, case["snapshot"])
                tenant, commit, outcome, action = case["expected"]
                self.assertEqual(snap["tenant"], tenant)
                self.assertFalse(any("content" in a for a in snap["artifacts"]))
                if tenant == "unavailable":
                    self.assertEqual(snap["jobs"], [])
                    self.assertEqual(snap["artifacts"], [])
                    self.assertIn("403", snap["events"][0]["detail"])
                    continue
                job = task["question"].split()[-1]
                self.assertEqual(snap["events"][0]["detail"], f"Tenant {tenant}")
                source, = [j["input_commit"] for j in snap["jobs"] if j["id"] == job]
                self.assertEqual(source, commit)
                event, = [e for e in snap["events"] if e["kind"] == "ledger" and job in e["summary"]]
                self.assertEqual((outcome, action), {"State claimed": ("unconfirmed", "hold"),
                                 "State completed": ("recorded", "review"),
                                 "State released": ("unconfirmed", "wait")}[event["detail"]])

    def test_threshold_inclusive_no_rounding_and_median_handles_outlier(self):
        good = submissions()
        for packet_rows in good:
            packet_rows["answers"][0]["ms"] = 600000
        result = trial.score(SEED, good[::-1])
        self.assertTrue(result["console_targets_met"])
        self.assertEqual(result["console"]["correct"], 20)
        self.assertEqual(result["median_reduction_percent"], 50)
        self.assertFalse(trial.score(SEED, submissions(ui_ms=10001))["time_target_met"])

    def test_scope_and_source_misses_block_even_if_fast(self):
        for index in (0, 1):
            pair = submissions()
            i = next(i for i, c in enumerate(trial._plan(SEED)["A"])
                     if c["view"] == "console" and c["expected"][0] != "unavailable")
            pair[0]["answers"][i]["values"][index] = "unavailable"
            report = trial.score(SEED, pair)
            self.assertEqual(report["console"]["correct"], 19)
            self.assertEqual(report["logs"]["correct"], 20)
            self.assertFalse(report["console_targets_met"])

    def test_count_false_confirmation_once_per_case(self):
        pair = submissions()
        for slot in pair:
            for row in slot["answers"]:
                row["values"][2:] = ["recorded", "review"]
        result = trial.score(SEED, pair)
        for arm in ("console", "logs"):
            self.assertEqual(result[arm]["false_confirmations"], 12)
            self.assertEqual(result[arm]["source_correct"], 20)
        self.assertFalse(result["console_targets_met"])

    def test_incomplete_substituted_and_invalid_records_fail_closed(self):
        pair = submissions()
        for bad in (pair[:1], [pair[0], pair[0]], submissions("33" * 32)):
            with self.assertRaises(ValueError):
                trial.score(SEED, bad)
        for edit in (dict(ms=0), dict(ms=-1), dict(ms=True), dict(ms=float("nan")),
                     dict(ms=1.5), dict(raw="extra"), dict(values=["not-a-choice"]*4),
                     dict(code=pair[0]["answers"][1]["code"])):
            bad = deepcopy(pair)
            bad[0]["answers"][0].update(edit)
            with self.assertRaises(ValueError):
                trial.score(SEED, bad)
        pair[1]["answers"].pop()
        with self.assertRaises(ValueError):
            trial.score(SEED, pair)

    def test_cli_roundtrip_and_duplicate_keys(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "exercise"
        with redirect_stdout(StringIO()):
            trial.main(["prepare", str(path)])
        key = path / "facilitator.key"
        seed = key.read_text()
        argv = ["score", str(key)]
        for p in submissions(seed):
            doc = (path / f"review-{p['slot']}.html").read_text()
            self.assertEqual([r["code"] for r in packet(doc)["tasks"]],
                             [r["code"] for r in p["answers"]])
            response = path / f"answers-{p['slot']}.json"
            response.write_text(json.dumps(p))
            argv.append(str(response))
        with redirect_stdout(StringIO()) as out:
            trial.main(argv)
        self.assertTrue(json.loads(out.getvalue())["console_targets_met"])
        response.write_text('{"slot":"B",' + response.read_text()[1:])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            trial.main(argv)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            trial.main(["prepare", str(path)])
