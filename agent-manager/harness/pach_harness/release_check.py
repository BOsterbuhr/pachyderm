"""Read the canonical B34 dependency graph. Exit 2 for hold, 1 for invalid input."""
import argparse
from collections import Counter
import csv
import io
import json
from pathlib import Path


_TRACKER = Path(__file__).resolve().parents[2] / "planning/backlog.csv"
_COLUMNS = ("ID", "Product item", "Workstream", "Task", "Owner", "Partner roles",
            "Requires", "Proposed location", "Acceptance criteria", "Report page",
            "Checks", "Status", "Evidence or scope", "Next acceptance check")
# Keep the original edges independently reviewable. Removing a dependency in
# the tracker must never silently shrink the production review.
_REQUIRES = {
    "B01": "-", "B02": "B01", "B03": "B01", "B04": "B01", "B05": "B01",
    "B06": "B05", "B07": "B05", "B08": "B06 B07", "B09": "B05", "B10": "B05",
    "B11": "B07 B08", "B12": "B08 B09 B10", "B13": "B11 B12", "B14": "B08",
    "B15": "B03 B12", "B16": "B08 B11", "B17": "B16", "B18": "B16",
    "B19": "B17 B18", "B20": "B04 B07", "B21": "B09 B19 B20",
    "B22": "B02 B13 B14 B15 B21 M05", "B23": "B22", "B24": "B23",
    "B25": "B23 B24", "B26": "B25 B15", "B27": "B11 B15 B23", "B28": "B27",
    "B29": "B26 B28", "B30": "B29 M06", "B31": "B30", "B32": "B30",
    "B33": "B30", "B34": "B30", "M01": "B05 B07", "M02": "M01 B08 B09",
    "M03": "M02 B11", "M04": "M03", "M05": "B13 M04", "M06": "M05", "M07": "M05",
    "M08": "M07", "M09": "M08", "M10": "M09",
}
_STATUSES = {"Queued", "Blocked", "Offline partial", "Live partial", "Pilot verified", "Implemented"}
_CRITERIA = ("Define load goals, on-call owner, support, key rotation and data-region rules. "
             "Repeat rollback and failure exercises. Production stays separately gated.")


def _read(text):
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    if tuple(reader.fieldnames or ()) != _COLUMNS:
        raise ValueError("Unexpected tracker columns")
    rows = {}
    for row in reader:
        ticket = row["ID"]
        if (None in row or not all(value and value.strip() for value in row.values())
                or ticket in rows or ticket not in _REQUIRES or row["Status"] not in _STATUSES):
            raise ValueError("Invalid ticket")
        if sorted(row["Requires"].split()) != sorted(_REQUIRES[ticket].split()):
            raise ValueError("Changed prerequisite")
        rows[ticket] = row
    if rows.keys() != _REQUIRES.keys() or rows["B34"]["Acceptance criteria"] != _CRITERIA:
        raise ValueError("Missing ticket or changed production requirements")
    return rows


def check():
    """Report tracker facts only. Operational proof and decisions are outside the CSV."""
    rows = _read(_TRACKER.read_text(encoding="utf-8-sig"))
    prerequisites = set()
    pending = rows["B34"]["Requires"].split()
    while pending:
        ticket = pending.pop()
        if ticket != "-" and ticket not in prerequisites:
            prerequisites.add(ticket)
            pending.extend(rows[ticket]["Requires"].split())
    return {
        "decision": "hold", "stage_authorized": False, "production_authorized": False,
        "tracker_rows": len(rows), "status_counts": dict(Counter(r["Status"] for r in rows.values())),
        "b34_status": rows["B34"]["Status"], "b34_prerequisites": sorted(prerequisites),
        "blocked_or_queued_prerequisites": sorted(
            t for t in prerequisites if rows[t]["Status"] in {"Blocked", "Queued"}),
        "unverified_by_tracker": ["support", "load", "data_region", "key_rotation",
                                  "on_call", "rollback_and_failure_exercises"],
        "separate_production_decision_required": True,
    }


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        report = check()
    except (OSError, csv.Error, ValueError):
        print(json.dumps(dict(decision="hold", stage_authorized=False, production_authorized=False,
                              separate_production_decision_required=True, reason="invalid_tracker")))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
