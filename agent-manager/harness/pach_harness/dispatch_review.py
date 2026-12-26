"""Read-only dispatch status for an observer in one tenant and project."""

import re

from .dispatch_store import _binding, _execution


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
