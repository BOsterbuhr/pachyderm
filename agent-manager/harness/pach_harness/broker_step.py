"""Claim and execute the pilot's one read-only capacity review."""

import json
import re

from . import live_shell
from .dispatch_pach import PYTHON_IMAGE, TENANT
from .live_pach import _encode, _id, _object, _require, _sha


TASK = _encode(dict(current_replicas=3, target_replicas=5, cpu_per_replica_m=250, free_m=400))

# Only this code and the four synthetic numbers cross the sandbox boundary.
_STEP = """import json, sys
task = json.load(sys.stdin)
added = task["target_replicas"] - task["current_replicas"]
shortfall = max(0, added * task["cpu_per_replica_m"] - task["free_m"])
print(json.dumps(dict(decision="HOLD" if shortfall else "PASS", shortfall_m=shortfall)))
"""


def _verify_native(binding, proof):
    """Reconstruct the original packet and the single native job's exact receipt."""
    _object(binding)
    project = _object(proof).get("project")
    _require(isinstance(project, str) and re.fullmatch(r"pam-[a-z0-9-]{0,27}[a-z0-9]", project),
             "Invalid pilot project")
    commit = _id(proof.get("commit"))
    spec = _id(proof.get("spec_commit"))
    identity = dict(schema=1, tenant=TENANT, project=project,
                    dispatch_id=_id(binding.get("dispatch_id")),
                    attempt_id=_id(binding.get("attempt_id")))
    packet = dict(identity, task_sha256=_sha(TASK))
    expected = dict(identity, input_commit=commit, spec_commit=spec,
                    packet_sha256=_sha(_encode(packet)))
    _require(_encode(binding) == _encode(expected), "Unexpected dispatch binding")

    reservation = _id(_object(proof.get("output")).get("reservation_id"))
    receipt = dict(expected, reservation_id=reservation)
    native = dict(project=project, repo="tasks", commit=commit, input_path="/task.json",
                  pipeline="review-notes", pipeline_version=1, image=PYTHON_IMAGE,
                  data_total=1, data_processed=1, spec_commit=spec, job=commit,
                  output_commit=commit, output_path="/receipt.json", output=receipt,
                  sha256=_sha(_encode(receipt)))
    _require(_encode(proof) == _encode(native), "Unexpected registration proof")
    return expected, reservation


def _verify(binding, proof):
    """A broker claim always requires a confirmed delivery in addition to native evidence."""
    native = dict(_object(proof))
    delivery = _id(native.pop("delivery_id", None))
    expected, reservation = _verify_native(binding, native)
    return expected, reservation, delivery


def execute(manager, shell, binding, proof):
    """Consume one release. A failure after claim requires host reconciliation."""
    verified, reservation, delivery = _verify(binding, proof)
    # The manager must match both IDs against the release before consuming it.
    body = dict(binding=verified, reservation_id=reservation, delivery_id=delivery)
    claim = _object(manager("claim", body))
    _require(_encode(claim) == _encode(dict(delivery_id=delivery, claimed=True)),
             "Delivery is unconfirmed or already claimed")

    payload = json.loads(TASK)
    step_digest = _sha(live_shell._encode(dict(source=_STEP, payload=payload)))
    policy_digest = _sha(live_shell._encode(live_shell._POLICY))
    receipt = _object(shell.run(source=_STEP, payload=payload))
    sandbox_id = receipt.get("sandbox_id")
    _require(receipt.get("deleted") is True and isinstance(sandbox_id, str)
             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", sandbox_id),
             "Unconfirmed sandbox disposal")
    _require(receipt.get("step_sha256") == step_digest
             and receipt.get("policy_sha256") == policy_digest,
             "Unexpected sandbox step or policy")
    result = _object(receipt.get("result"))
    _require(_encode(result) == _encode(dict(decision="HOLD", shortfall_m=100)),
             "Unexpected capacity result")
    return dict(delivery_id=delivery, sandbox_id=sandbox_id, deleted=True,
                policy_sha256=policy_digest, result=result)
