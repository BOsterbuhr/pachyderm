"""Deterministic provider for the offline integration scenario."""
from .manager import STAGING


class FixtureModel:
    def next_step(self, context):
        history = context["history"]
        if context["agent"] == "planner":
            if not history:
                return {"kind": "tool", "name": "read_ticket", "args": {}}
            if history[-1]["event"] == "child_completed":
                return {"kind": "complete", "output": history[-1]["output"]}
            return {"kind": "delegate", "agent": "runner",
                    "task": "Inspect cart and propose the requested staging scale."}
        if not history:
            return {"kind": "tool", "name": "inspect_deployment", "args": {}}
        if history[-1]["event"] == "review" and history[-1]["decision"] == "simulated":
            return {"kind": "complete",
                    "output": "Staging proposal reviewed in simulation. No external write."}
        return {"kind": "propose", "action": dict(STAGING)}
