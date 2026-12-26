# Run a simulated review under companion control

Submit one run through the [companion CLI](companion.md), give a parent and
child three [Manager v1 steps](tool-service.md), then export the result.
Both listeners use the same run ID and SQLite database. The simulation
contacts no model, cluster or deployment target. An authorized reader can
[follow the same run in the read-only Console](controlled-view.md).

**Before upgrading an existing database**, stop every reader and writer and
back up the private database. Start the updated companion server first.
It upgrades schema 1 to 2. The step service needs schema 2 to bind a run.
Keep both listeners on the same release. To roll back, stop both,
preserve the newer database and reconcile any intervening work before
restoring the backup with the older release. Never edit the version number.

## Run the six-agent check

From the repository root, use Python 3.11+ and OpenSSL. The [scenario
test](../harness/tests/test_controlled_scenario.py) creates three temporary
certificate authorities, a fresh database and three loopback listeners.
It requires no existing pilot installation.

```sh
(cd harness && python3 -B -S -W error -m unittest -v tests.test_controlled_scenario)
```

The test repeats the first spawn, restarts the step listener after turn 10
and checks all 22 events through a separate observer. It expects six agents,
one simulated job, a HOLD recommendation and zero remaining units. The
summary becomes ready because the review finished. The test removes the
temporary database and credentials on exit.

## 1. Start the companion

Use three terminals in the Agent Manager repository root, Python 3.11+ and
OpenSSL. This exercise creates two temporary certificate authorities. The
companion accepts the operator certificate. The step service accepts only
the parent and child certificates. Keep their policies and keys separate.

In terminal 1, create a fresh private directory and start the companion.
Copy the printed path into `PRIVATE` in terminals 2 and 3.

```sh
umask 077
PRIVATE=$(mktemp -d)
: "${PRIVATE:?}"
printf '%s\n' "$PRIVATE"
PYTHONPATH=harness python3 -B -S - "$PRIVATE" <<'PY'
import json, sys
from pathlib import Path
from pach_harness.dispatch_demo import certificates

root = Path(sys.argv[1])
scope = dict(tenant="pilot", project="review", role="manager")

def issue(name, clients):
    directory = root / name
    directory.mkdir(mode=0o700)
    principals = {client: ("pilot", "review", "manager") for client in clients}
    issued = certificates(directory, "review", principals=principals)
    pins = {client: issued[client] for client in clients}
    grants = [dict(**scope, sha256=pin) for pin in pins.values()]
    with (directory / "policy.json").open("x") as out:
        json.dump(dict(schema=1, principals=grants), out)
    return pins

issue("control", ["operator"])
actors = issue("steps", ["a1", "a2"])
with (root / "admission.json").open("x") as out:
    json.dump(dict(schema=1, tenant="pilot", project="review", key="sample-1",
                   goal="Review quota", budget=8, actors=actors), out)
PY
PYTHONPATH=harness python3 -B -S -m pach_harness.companion_server \
  --endpoint https://127.0.0.1:18444 --tls-dir "$PRIVATE/control/service" \
  --identity-policy "$PRIVATE/control/policy.json" --database "$PRIVATE/control.db"
```

## 2. Submit and bind the run

In terminal 2, submit the same tenant, project, key, goal and budget as in
the admission file. This revision pin hashes a synthetic label. The first
export should say `pending` and leave no file.

```sh
: "${PRIVATE:?Set PRIVATE to the path from terminal 1}"
pam_control() {
  PYTHONPATH=harness python3 -B -S -m pach_harness.companion \
    --endpoint https://127.0.0.1:18444 --tls-dir "$PRIVATE/control/operator" \
    --tenant pilot --project review "$@"
}
REVISION=$(python3 -B -S -c 'import hashlib; print(hashlib.sha256(b"synthetic-review-v1").hexdigest())')
RUN_ID=$(pam_control submit --key sample-1 --goal "Review quota" --budget 8 \
  --revision "$REVISION" | python3 -B -S -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')
: "${RUN_ID:?Check the original submission}"
pam_control export "$RUN_ID" --output "$PRIVATE/summary.json"
PYTHONPATH=harness python3 -B -S -m pach_harness.tool_service \
  --endpoint https://127.0.0.1:18445 --tls-dir "$PRIVATE/steps/service" \
  --identity-policy "$PRIVATE/steps/policy.json" --admission "$PRIVATE/admission.json" \
  --control-db "$PRIVATE/control.db" --run-id "$RUN_ID" --revision "$REVISION" --create
```

The listener prints the same run ID. Use `--create` once to bind an active
root with no prior attempts or children. Omit it on restart and keep all
other arguments, including the original actor assignments. This mode stores
the tree in the control database and needs no `--case` directory. Assign
each child a certificate pin in advance. A spawn is denied if the next
actor ID has no pin.

## 3. Drive the review and check the budget

In terminal 3, set `RUN_ID` to the ID printed by the step listener.

```sh
: "${PRIVATE:?}" "${RUN_ID:?}"
PARENT_TLS="$PRIVATE/steps/a1"
CHILD_TLS="$PRIVATE/steps/a2"
```

Run the [three host calls](tool-service.md#drive-the-host) in that terminal.
The coordinator spawns Capacity, the child reports a 100m shortfall and
the coordinator completes with HOLD. Repeat those identical calls to check
that new delivery IDs return the original results without spending more units.

Stop the step listener with Ctrl-C in terminal 2. Leave the companion running
and use the same shell in terminal 2 to inspect and export.

```sh
pam_control inspect "$RUN_ID"
pam_control export "$RUN_ID" --output "$PRIVATE/summary.json"
```

Expect `completed`, five units remaining and a `ready` summary. The review
finished even though its recommendation was HOLD. The summary is unsigned
and the target effect stays unknown.

## What to expect on interruption

- Each new simulated turn costs one unit, including a spawn. A recorded
  `tool_rejected` also costs one unit and leaves the checkpoint unchanged.
  The control database commits each successful turn’s budget, tree state,
  event and receipt together. It stores the goal and simulated content in
  plaintext. A local checksum covers the checkpoint and logical calls.
  A mismatch blocks reads and further turns. This cannot detect a coordinated
  rewrite or a rollback of the whole ledger. Preserve independent backups.
- All actors inherit the [revision's tool list](run-control.md#host-only-decisions).
  The default supports this example. To allow a simulated file write or
  pipeline run, use `register_revision` before submitting a fresh revision.
  A bound root uses the step service for all delegation and turns. The
  separate `delegate` and `attempt` methods cannot add work to it.
- For an active run, `pam_control suspend "$RUN_ID"` stops the entire tree.
  Subsequent new calls and cached reads are denied. Suspension is permanent.
  Suspended and incomplete reviews leave exports pending.
- A bound tree reports `held` when the next actor cannot take another turn,
  the shared budget is exhausted or the tree has ended without completing
  every branch. The operator can still recover an exact receipt or suspend
  the run. Export stays pending. Use the updated companion CLI to read
  this state. Older clients will reject it.
- Every retry needs current authorization. Repeat only the original actor,
  call ID, checkpoint and proposal. If the outcome remains unknown, hold for
  reconciliation. Never use a fresh ID to bypass a missing receipt.

Stop both listeners after the exercise. Keep the database and credentials
private. Dispose of the temporary keys when finished. This exercise covers
local recovery only. Native dispatch and the PostgreSQL outbox are separate.
