"""Closed public vocabulary for synthetic child capacity reports."""

from .live_pach import _CREDENTIAL, _MAX_REPORT, _sha


def _require(ok):
    if not ok:
        raise ValueError("invalid_report")


def _capacity(count, cpu):
    replicas = {1: "one requested replica", 2: "two requested replicas"}.get(
        count, f"{count} requested replicas")
    verb = "needs" if count == 1 else "need"
    return f"Capacity: {replicas} at {cpu}m each {verb} {count * cpu}m.\n".encode()


def _inventory(free):
    return f"Inventory: the example project has {free}m free.\n".encode()


def _quota(quota):
    return f"Synthetic quota report · {quota}m\n".encode()


def _templates():
    for count in range(1, 17):
        for cpu in range(50, 2001, 50):
            yield _capacity(count, cpu)
    for cpu in range(0, 8001, 25):
        yield _inventory(cpu)
        yield _quota(cpu)


# Recheck legacy reservations without storing report bodies or trusting a
# caller-supplied policy flag. Only these 1,282 reviewed pins can resolve.
_APPROVED = frozenset((len(raw), _sha(raw)) for raw in _templates()
                      if not _CREDENTIAL.search(raw.decode()))


def approved_pin(size, digest):
    return (size, digest) in _APPROVED


def validate_report(raw, *, remaining=_MAX_REPORT):
    """Validate the actual upload or exact readback without rewriting either."""
    _require(type(raw) is bytes and 0 < len(raw) <= _MAX_REPORT)
    if len(raw) > remaining:
        raise ValueError("budget_exhausted")
    pin = len(raw), _sha(raw)
    _require(approved_pin(*pin))
    return pin


def prepare_report(fields: dict) -> bytes:
    """Project a controlled synthetic finding onto public metrics only."""
    _require(type(fields) is dict and 1 <= len(fields) <= 3)
    facts = fields.copy()
    _require(all(type(key) is str for key in facts))
    # Drop the entire optional annotation before rendering or hashing anything.
    note = facts.pop("private_note", "")
    _require(type(note) is str and len(note) <= 4096)
    _require(all(type(value) is int and 0 <= value <= 8000 for value in facts.values()))
    if facts.keys() == {"additional_replicas", "cpu_per_replica_m"}:
        raw = _capacity(facts["additional_replicas"], facts["cpu_per_replica_m"])
    elif facts.keys() == {"free_m"}:
        raw = _inventory(facts["free_m"])
    elif facts.keys() == {"quota_m"}:
        raw = _quota(facts["quota_m"])
    else:
        raise ValueError("invalid_report")
    validate_report(raw)
    return raw
