"""Compare fixed candidate restrictions with a pinned, signed event history offline."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from . import archive

_IMAGE = re.compile(r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}")


def _policy(path):
    raw = archive._read(path, 4096)
    policy = archive._json(raw)
    fields = {"format", "require_policy_sha256", "deny_tools", "max_depth", "max_turns"}
    if (not isinstance(policy, dict) or set(policy) != fields
            or policy["format"] != "pam-event-restrictions/v1"
            or not isinstance(policy["require_policy_sha256"], str)
            or not archive._DIGEST.fullmatch(policy["require_policy_sha256"])
            or type(policy["max_depth"]) is not int or not 0 <= policy["max_depth"] <= 3
            or type(policy["max_turns"]) is not int or not 0 <= policy["max_turns"] <= 210):
        raise ValueError("Invalid candidate")
    deny = policy["deny_tools"]
    if (not isinstance(deny, list)
            or not all(isinstance(name, str) and name in archive._EVENT_KINDS for name in deny)
            or len(set(deny)) != len(deny)):
        raise ValueError("Invalid tool restriction")
    return policy, sha256(raw).hexdigest()


def compare_archive(directory: Path, *, trusted_key: Path, snapshot_sha256: str,
                    candidate: Path) -> dict:
    """Report hypothetical denials only. Do not replay calls or estimate later outcomes."""
    report = archive.verify_archive(directory, trusted_key=trusted_key)
    tree = report["snapshot"]
    # Bind to the same canonical bytes that passed signature and inventory checks.
    # A valid signature on another run does not select that run for this review.
    if (report["integrity"] != "verified" or report["completeness"] != "complete"
            or report["gaps"] or tree["mode"] != "live-pilot"
            or sha256(archive._encode(tree)).hexdigest() != snapshot_sha256):
        raise ValueError("Expected a complete pinned live archive")
    receipts = tree["sandbox_receipts"]
    if (not receipts or len({r["revision"] for r in receipts}) != 1
            or any(not _IMAGE.fullmatch(row["image"]) for row in receipts + tree["jobs"])):
        raise ValueError("Expected a single sandbox revision and digest-pinned images")

    policy, digest = _policy(candidate)
    depths = {agent["id"]: agent["depth"] for agent in tree["agents"]}
    differences = []
    for event, receipt in zip(tree["events"], receipts, strict=True):
        seq, actor, tool = event["seq"], event["agent_id"], event["tool"]
        reasons = []
        if receipt["policy_sha256"] != policy["require_policy_sha256"]:
            reasons.append("sandbox_policy")
        if tool in policy["deny_tools"]:
            reasons.append("tool")
        # Enforce a depth cap at the spawn itself and on already recorded descendants.
        if depths[actor] + (tool == "spawn_agent") > policy["max_depth"]:
            reasons.append("depth")
        if seq > policy["max_turns"]:
            reasons.append("turn_budget")
        if reasons:
            differences.append(dict(seq=seq, agent_id=actor, recorded_tool=tool,
                                    candidate="would_block", reasons=reasons))

    return dict(format="pam-policy-comparison/v1", mode="offline_event_comparison",
                snapshot_sha256=snapshot_sha256, candidate_sha256=digest,
                recorded_policy_sha256=receipts[0]["policy_sha256"],
                events_checked=len(tree["events"]), differences=differences,
                target_effect="unknown")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--trusted-key", required=True, type=Path)
    parser.add_argument("--snapshot-sha256", required=True)
    parser.add_argument("--candidate", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = compare_archive(**vars(args))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps(dict(status="blocked", error="Check signed evidence, pins and candidate")))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
