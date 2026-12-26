"""Generate only published synthetic cases and a deliberately incomplete simulation."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "harness"))
from pach_harness import console, view_service


def pages():
    cases = {key: view_service._page(
        (ROOT / "evidence" / f"Host-{key}-Console.html").read_text()).decode()
        for key in ("HOLD", "PASS")}
    run = dict(run_id="stopped-review", goal="Review a stopped branch", mode="simulation",
               project="example", tenant="synthetic", version=2, agents=[
                   dict(id="a1", name="Parent", status="suspended", task="Coordinate"),
                   dict(id="a2", parent_id="a1", name="Inventory", status="failed",
                        task="Look up inventory", result="No inventory"),
                   dict(id="a3", parent_id="a1", name="Capacity", status="cancelled",
                        task="Check capacity")], events=[
                   dict(seq=1, agent_id="a2", kind="error", summary="Inventory unavailable"),
                   dict(seq=2, agent_id="a3", kind="cancel", summary="Stopped after failure")])
    cases["STOPPED"] = view_service._page(console.render(run, observer=True)).decode()
    return cases


if __name__ == "__main__":
    print(json.dumps(pages()))
