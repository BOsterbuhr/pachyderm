"""Export the tree's tool contracts offline with python3 -m pach_harness.catalog.

For a turn, pass context["tools"] to catalog and validate_call. The selected
name plus its {args, reason} input form the existing AgentTree.apply request.
Discovery grants no authority. The host still binds the turn and caller, checks
resource access, and supplies any journal identifiers outside the model input.
"""

import argparse
from copy import deepcopy
import json
import re

from .tree import TOOLS, bounded


_DESCRIPTIONS = {
    "spawn_agent": "Delegate a task to a new child with a unique printable name.",
    "list_agents": "List this agent's descendants.",
    "inspect_agent": "Inspect a descendant's state and public result.",
    "wait_agent": "Wait for a descendant to reach a terminal state.",
    "cancel_agent": "Cancel pending work in a descendant's subtree.",
    "pfs_put": "Publish a text file and return its commit handle.",
    "pfs_get": "Read an artifact owned by this agent or a descendant.",
    "pps_run": "Run review-notes on this agent's own commit.",
    "pps_inspect": "Inspect a job owned by this agent or a descendant.",
    "complete": "Finish this turn's agent after all descendants have stopped.",
}


def _text(limit, pattern=r"^[\s\S]*\S[\s\S]*$"):
    return {"type": "string", "minLength": 1, "maxLength": limit, "pattern": pattern}


# AgentTree uses Python's stricter Unicode isprintable check on name and reason.
_LINE = r"^(?=.*\S)[^\x00-\x1f\x7f-\x9f\u2028\u2029]+$"
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}"
_FIELDS = {
    "reason": dict(_text(240, _LINE), description="One printable line of public purpose."),
    "name": _text(48, _LINE),
    "task": _text(2048),
    "id": _text(8192, r"^a[1-9][0-9]*$"),
    "path": _text(200, rf"^/?{_SEGMENT}(/{_SEGMENT})*$"),
    "content": _text(8192),
    "commit": _text(8192, r"^c[1-9][0-9]*$"),
    "pipeline": {"type": "string", "enum": ["review-notes"]},
    "job": _text(8192, r"^j[1-9][0-9]*$"),
    "result": _text(2048),
}
_LIVE_FIELDS = {
    **_FIELDS,
    "commit": _text(32, r"^[a-f0-9]{32}$"),
    "job": _text(32, r"^[a-f0-9]{32}$"),
    "path": {"type": "string", "enum": ["/report.md"]},
}


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _check_scope(available):
    if not isinstance(available, dict) or not available.keys() <= TOOLS.keys():
        raise ValueError("Unknown tool scope")
    for name, args in available.items():
        if not isinstance(args, dict) or args.keys() != TOOLS[name].keys():
            raise ValueError("Unexpected tool signature")


def catalog(available: dict = TOOLS, *, live: bool = False) -> dict:
    """Return fresh declarations, restricted to the host's turn when supplied."""
    _check_scope(available)
    rules = _LIVE_FIELDS if live else _FIELDS
    tools = []
    for name, fields in TOOLS.items():
        if name in available:
            args = _object(**{field: rules[field] for field in fields})
            schema = _object(args=args, reason=rules["reason"])
            tools.append({"name": name, "description": _DESCRIPTIONS[name],
                          "inputSchema": deepcopy(schema)})
    mode = "live" if live else "local"
    return {"version": "pach_harness.tree.v1",
            "coverage": f"Explicit {mode} tree calls only. Hidden delegation is unobserved.",
            "tools": tools}


def validate_call(call: dict, available: dict, *, live: bool = False) -> dict:
    """Check the decoded request against a host-selected turn without executing it."""
    _check_scope(available)
    if not isinstance(call, dict) or call.keys() != {"tool", "args", "reason"}:
        raise ValueError("Invalid call")
    tool, args = call["tool"], call["args"]
    if not isinstance(tool, str) or tool not in available:
        raise ValueError("Unavailable tool")
    if not isinstance(args, dict) or args.keys() != TOOLS[tool].keys():
        raise ValueError("Unexpected tool arguments")
    rules = _LIVE_FIELDS if live else _FIELDS
    for key, value in {**args, "reason": call["reason"]}.items():
        field = rules[key]
        bounded(value, field.get("maxLength", 8192))
        if ("enum" in field and value not in field["enum"]
                or "pattern" in field and not re.fullmatch(field["pattern"], value)
                or key in ("reason", "name") and not value.isprintable()):
            raise ValueError("Invalid tool field")
    return deepcopy(call)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="Describe live handles and path limits offline. No connections.")
    print(json.dumps(catalog(live=parser.parse_args().live), indent=2, allow_nan=False))
