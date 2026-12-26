"""Offline planning exercise. All ticket, deployment and quota data are synthetic."""

GOAL = (
    "Review simulated CHG-1842 for stage-01/shop/cart, from 3 to 5 replicas. "
    "Check scope, quota and recovery. Publish a review only. Do not deploy."
)

_TEAMS = {
    "Coordinator": {
        "Scope": "Verify the ticket and snapshot against the requested staging change.",
        "Capacity": "Check two extra 250m CPU requests against 400m of free staging quota.",
        "Recovery": "Review the proposed readiness threshold and rollback target.",
    },
    "Scope": {
        "Ticket": "Check that CHG-1842 covers only stage-01/shop/cart from 3 to 5 replicas.",
        "Snapshot": "Check the simulated staging target and starting replica count.",
    },
}
_FINDINGS = {
    "Ticket": "PASS - CHG-1842 names stage-01/shop/cart only, from 3 to 5 replicas.",
    "Snapshot": "PASS - The stage-01/shop/cart snapshot shows 3 ready replicas at R1.",
    "Recovery": "PASS - Plan calls for rollback to 3 if fewer than 5 are ready after 5 minutes.",
}
_REPORT = "/reviews/CHG-1842.md"


def _call(tool, reason, **args):
    return {"tool": tool, "args": args, "reason": reason}


class TreeFixture:
    def next_call(self, context: dict) -> dict:
        name = context["agent"]["name"]
        history = context["history"]
        if name in _FINDINGS:
            return _call("complete", f"Return the simulated {name.lower()} check.",
                         result=_FINDINGS[name])
        if name == "Capacity":
            required, free = (5 - 3) * 250, 400
            finding = (f"HOLD - Need {required}m CPU, only {free}m free. "
                       f"Free another {required - free}m and recheck quota."
                       if required > free else f"PASS - {free}m covers {required}m CPU.")
            return _call("complete", "Report the simulated CPU quota margin.", result=finding)

        team = _TEAMS[name]
        children = {child["name"]: child for child in context["children"]}
        for role, task in team.items():
            if role not in children:
                return _call("spawn_agent", task, name=role, task=task)

        results = {call["tool"]: call["result"] for call in history}
        if name == "Coordinator" and "list_agents" not in results:
            return _call("list_agents", "Check the review roster before collecting results.")
        waited = {call["args"]["id"] for call in history if call["tool"] == "wait_agent"}
        for role in team:
            child_id = children[role]["id"]
            if child_id not in waited:
                return _call("wait_agent", f"Collect the {role.lower()} finding.", id=child_id)
        if name == "Coordinator":
            if "inspect_agent" not in results:
                return _call("inspect_agent", "Check the quota calculation before reporting.",
                             id=children["Capacity"]["id"])
            children["Capacity"] = results["inspect_agent"]

        findings = {role: children[role].get("result") or f"HOLD - Missing {role} review."
                    for role in team}
        blockers = [f for f in findings.values() if not f.startswith("PASS - ")]
        verdict = "HOLD" if blockers else "PASS"
        if name == "Scope":
            details = " ".join(f.partition(" - ")[2] or f for f in findings.values())
            return _call("complete", "Combine the ticket and snapshot checks.",
                         result=f"{verdict} - {details}")

        if "pfs_put" not in results:
            report = (f"# CHG-1842 staging review - {verdict}\n\n"
                      "Simulated planning exercise only. No deployment performed.\n\n")
            report += "".join(f"- **{role}** {f}\n" for role, f in findings.items())
            return _call("pfs_put", "Publish the simulated review and next steps.",
                         path=_REPORT, content=report)
        commit = results["pfs_put"]["commit"]
        if "pps_run" not in results:
            return _call("pps_run", "Record counts and a digest for this review revision.",
                         pipeline="review-notes", commit=commit)
        job = results["pps_run"]
        if "pps_inspect" not in results:
            return _call("pps_inspect", "Check the review-notes job status.", job=job["job"])
        if results["pps_inspect"]["status"] != "success":
            return _call("complete", "Flag the missing review metadata.",
                         result=f"Simulated CHG-1842 review incomplete. Check job {job['job']}.")
        if "pfs_get" not in results:
            return _call("pfs_get", "Read the metadata from the job's output commit.",
                         commit=job["output_commit"])
        metadata = results["pfs_get"]
        if not metadata["content"].strip():
            return _call("complete", "Flag the empty review metadata.",
                         result=f"Simulated CHG-1842 review incomplete. Check job {job['job']}.")
        issues = " ".join(f.removeprefix("HOLD - ") for f in blockers)
        return _call("complete", "Return the review decision and its evidence.",
                     result=f"Simulated CHG-1842 review - {verdict}. "
                            f"{issues + ' ' if issues else ''}No deployment performed. "
                            f"Report {_REPORT} at {commit}. Job {job['job']} produced "
                            f"{metadata['path']} at {job['output_commit']}.")
