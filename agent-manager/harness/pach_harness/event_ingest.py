"""Reassemble bounded Manager v1 tool events against a trusted host manifest."""

from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import re
from threading import Lock

from . import envelopes
from .archive import _EVENT_KINDS, _SECRET
from .host_step import _step_id
from .native_identity import Principal, _LABEL, _SUBJECT, _valid_principal
from .tree import MAX_AGENTS


_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                  r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)")


@dataclass(frozen=True, slots=True, repr=False)
class Assignment:
    """Host-selected producer and digest of the whole canonical v1 event envelope."""

    run_id: str
    seq: int
    step_id: str
    producer: Principal
    actor: str
    tool: str
    sha256: str


def _producer(value, tenant, project):
    return (type(value) is Principal and all(type(v) is str for v in (
        value.subject, value.tenant, value.project, value.role, value.principal))
        and value.tenant == tenant and value.project == project
        and value.role in ("manager", "worker") and _SUBJECT.fullmatch(value.subject)
        and _valid_principal(value.principal))


def _check(valid):
    if not valid:
        raise ValueError("invalid_event_assignment")


class EventIngest:
    """One host-owned run. Only deliver credentials, step IDs and bytes across the boundary."""

    def __init__(self, *, tenant, project, run_id, expected, assignments, authenticate):
        _check(all(type(v) is str and _LABEL.fullmatch(v) for v in (tenant, project))
               and type(run_id) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id)
               and type(expected) is int and 1 <= expected <= 210
               and type(assignments) in (tuple, list) and len(assignments) == expected
               and callable(authenticate))
        self._steps = {}
        for seq, item in enumerate(assignments, 1):
            _check(type(item) is Assignment and type(item.seq) is int and item.seq == seq
                   and all(type(v) is str for v in (
                       item.run_id, item.actor, item.tool, item.step_id, item.sha256))
                   and item.run_id == run_id and _producer(item.producer, tenant, project)
                   and item.actor in {f"a{n}" for n in range(1, MAX_AGENTS + 1)}
                   and item.tool in _EVENT_KINDS and re.fullmatch("[a-f0-9]{64}", item.sha256)
                   and item.step_id == _step_id(run_id, item.actor, seq)
                   and item.step_id not in self._steps)
            self._steps[item.step_id] = replace(item, producer=replace(item.producer))
        self._authenticate = authenticate
        self._seen = {}
        self._early = set()
        self._lock = Lock()

    def ingest(self, credential, step_id, raw):
        """Return True for a new event and False for an authenticated exact retry."""
        slot = self._steps.get(step_id) if type(step_id) is str else None
        if slot is None:
            raise PermissionError("event_denied")
        owner = slot.producer
        try:
            current = self._authenticate(credential, tenant=owner.tenant, project=owner.project,
                                         role=owner.role, run_id=slot.run_id, step_id=slot.step_id)
            if not _producer(current, owner.tenant, owner.project) or current != owner:
                raise PermissionError
        except Exception:
            raise PermissionError("event_denied") from None

        try:
            # read_event also wraps historical bare events. They have no version or run
            # on the wire and must never enter through this producer interface.
            row = envelopes.read_event(slot.run_id, raw)
            event = row["event"]
            if ("version" not in envelopes._load(raw)
                    or sha256(envelopes._dump(row)).hexdigest() != slot.sha256
                    or (event["seq"], event["agent_id"], event.get("tool"))
                    != (slot.seq, slot.actor, slot.tool)
                    or event["kind"] != _EVENT_KINDS[slot.tool]
                    or _SECRET.search(event["summary"]) or _SECRET.search(event["detail"])
                    or not _UTC.fullmatch(event["at"])):
                raise ValueError
            at = datetime.fromisoformat(event["at"])
        except ValueError:
            raise ValueError("invalid_event") from None

        seq = slot.seq
        wire_digest = sha256(raw).digest()
        with self._lock:
            if seq in self._seen:
                if self._seen[seq] != (at, wire_digest):
                    raise ValueError("conflicting_event")
                return False
            # Compare by host sequence, including across gaps, never by arrival order.
            for other, (timestamp, _) in self._seen.items():
                if (other < seq and timestamp > at) or (other > seq and timestamp < at):
                    raise ValueError("event_time_order")
            if any(n not in self._seen for n in range(1, seq)):
                self._early.add(seq)
            self._seen[seq] = (at, wire_digest)
            return True

    def report(self):
        """Expose coverage only. A complete producer history cannot confirm a target effect."""
        with self._lock:
            expected = len(self._steps)
            gaps = [n for n in range(1, expected + 1) if n not in self._seen]
            return dict(expected=expected, received=sorted(self._seen), gaps=gaps,
                        contiguous_through=gaps[0] - 1 if gaps else expected,
                        out_of_order=sorted(self._early), completeness="partial" if gaps else "complete",
                        target_effect="unknown")
