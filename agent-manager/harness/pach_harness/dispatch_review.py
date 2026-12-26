"""Read-only dispatch status for an observer in one tenant and project."""

import argparse
import json
from pathlib import Path
import re
import sys

from .dispatch_pach import DispatchClient
from .dispatch_store import _binding, _execution
from .live_pach import PachError, _encode, _json, _sha


# A claim is consumed before the sandbox starts. Only a durable completion
# establishes a recorded execution. Neither state confirms any target change.
_COUNTS = {
    "bound": (0, 0, 0),
    "reserved": (1, 0, 0),
    "released": (1, 1, 0),
    "claimed": (1, 1, 1),
    "completed": (1, 1, 1),
}


def _receipt_id(record, key):
    value = record.get(key) if type(record) is dict else None
    if type(value) is not str or not re.fullmatch("[a-f0-9]{32}", value):
        raise ValueError("Invalid dispatch receipt identifier")
    return value


def project_state(client, binding: dict) -> dict:
    """Inspect once per read. Never reuse a prior projection after revocation."""
    case = _binding(binding)
    reply = client("inspect", case.copy())
    state = reply.get("state") if type(reply) is dict else None
    if type(state) is not str or state not in _COUNTS:
        raise ValueError("Unrecognized dispatch state")
    counts = tuple(reply.get(k) for k in ("reservations", "deliveries", "claims"))
    if any(type(n) is not int for n in counts) or counts != _COUNTS[state]:
        raise ValueError("Inconsistent dispatch counts")

    receipt = reply.get("receipt")
    if counts[0]:
        _receipt_id(receipt, "reservation_id")
        echoed = {k: v for k, v in receipt.items() if k != "reservation_id"}
        if _binding(echoed) != case:
            raise ValueError("Receipt does not match this dispatch")
    elif receipt is not None:
        raise ValueError("Unexpected dispatch receipt")

    outcome, guidance, deleted = "pending", "wait", None
    if state == "claimed":
        outcome, guidance = "unknown", "hold"
    elif state == "completed":
        execution = reply.get("execution")
        # Apply the store's typed receipt validation. Inspection does not
        # independently establish provenance or expose a broker payload.
        _execution(execution, _receipt_id(execution, "delivery_id"))
        outcome, guidance, deleted = "recorded", "review", True

    return dict(tenant=case["tenant"], project=case["project"],
                dispatch_id=case["dispatch_id"], attempt_id=case["attempt_id"],
                state=state, reservations=counts[0], deliveries=counts[1], claims=counts[2],
                outcome=outcome, guidance=guidance, sandbox_deleted=deleted)


def _read_case(case, tenant, project):
    """Accept only the canonical binding.json written before dispatch submission."""
    with (case / "binding.json").open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("Oversized dispatch case")
    record = _json(raw)
    if record.keys() != {"binding", "packet"} or _encode(record) != raw:
        raise ValueError("Expected a canonical dispatch case")
    binding = _binding(record["binding"])
    if (binding["tenant"], binding["project"]) != (tenant, project):
        raise ValueError("Dispatch scope mismatch")
    packet = record["packet"]
    digest = packet.get("task_sha256") if type(packet) is dict else None
    identity = {k: binding[k] for k in ("schema", "tenant", "project", "dispatch_id", "attempt_id")}
    if (type(digest) is not str or not re.fullmatch("[a-f0-9]{64}", digest)
            or _encode(packet) != _encode(dict(identity, task_sha256=digest))
            or _sha(_encode(packet)) != binding["packet_sha256"]):
        raise ValueError("Dispatch packet mismatch")
    return binding


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse would otherwise echo unknown arguments to stderr.
        super().error("Invalid observer arguments. See --help.")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True,
                        help="Observer TLS directory for the forwarded service on 127.0.0.1:18443")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--case", type=Path, required=True, help="Directory containing binding.json")
    args = parser.parse_args(argv)
    try:
        binding = _read_case(args.case, args.tenant, args.project)
        status = project_state(DispatchClient(args.directory), binding)
    except (OSError, ValueError, RecursionError, PachError):
        # Never print certificate paths, case data or a transport error body.
        print("Inspection unavailable. Hold the case and check scope and access.", file=sys.stderr)
        return 2
    print(json.dumps(status, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
