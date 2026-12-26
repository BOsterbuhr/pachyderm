"""Manager boundary for the offline fixture. No external actions or credentials."""
import hashlib
import json
from typing import Protocol

STAGING = {"cluster": "stage-01", "namespace": "shop", "deployment": "cart", "replicas": 5}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Manager(Protocol):
    """Both operations are pure here. Live decisions require authenticated receipts."""
    def proposal(self, run_id: str, step: int, action: dict, scope: dict) -> dict: ...
    def review(self, pending: dict, digest: str, submitted: dict, allow: bool) -> dict: ...


class SimulationManager:
    """No Kubernetes client. Only the fixed synthetic staging case is reviewable."""
    def proposal(self, run_id, step, action, scope):
        if not scope or canonical(action) != canonical(scope) or scope != STAGING:
            raise ValueError("Proposal outside the staging fixture")
        record = {"run": run_id, "step": step, "actor": "runner", "tool": "scale",
                  "ticket": "CHG-1842", "action": action, "uid": "U1",
                  "resourceVersion": "R1", "from_replicas": 3}
        record["digest"] = hashlib.sha256(canonical(record).encode()).hexdigest()
        return record

    def review(self, pending, digest, submitted, allow):
        trusted = self.proposal(pending["run"], pending["step"], pending["action"], STAGING)
        if digest != trusted["digest"] or canonical(pending) != canonical(trusted):
            raise ValueError("Review does not match the current proposal")
        if not allow:
            return {"decision": "denied"}
        if canonical(submitted) != canonical(pending["action"]):
            return {"decision": "invalidated", "reason": "submitted action changed"}
        return {"decision": "simulated", "target": pending["action"], "external_writes": 0}
