# Cancel one OpenShell microVM and reconcile it

The [live cancellation receipt](../evidence/cancellation.json) records cancellation during execution. An independent broker instance observed the orphaned VM, confirmed disposal by exact ID and refused to execute the attempt again. The interrupted guest's outcome remains unknown. This synthetic receipt is unsigned.

This B21 drill starts **one synthetic attempt**. The only guest code sleeps for ten seconds and would emit JSON null. The host requests cancellation after it observes an allocated sandbox and an execution attempt. It deliberately interrupts the owner's normal disposal so a separate process must recover the orphan. No model, Pachyderm worker, Kubernetes credentials or external action is involved.

## Prepare the pilot

Use the disposable Apple silicon installation in the [integration guide](../README.md) with the [pinned OpenShell 0.1.10 tools and Python image](stack.lock.json). The private runtime and its `home` directory must belong to the operator and have mode 0700. The CLI must be an owned executable at `os10/bin/openshell`. Keep the gateway under exclusive operator control until the drill finishes. OpenShell 0.1.10 takes a sandbox name for deletion, so concurrent name replacement between the identity check and the delete request would invalidate this exercise.

If the gateway is stopped, run the following from the Agent Manager root in its own terminal.

```sh
sh ops/start-vm.sh "$PWD/.runtime"
```

In a second terminal, register the gateway if needed and run the probe. Use the absolute path of the prepared runtime. A successful run prints a single JSON object to stdout and the new attempt ID to stderr. Preserve the ID even when the command fails.

```sh
export RUNTIME="$PWD/.runtime"
sh ops/start-vm.sh "$RUNTIME" register
cd harness
python3 -B -S -m pach_harness.cancel_probe --runtime "$RUNTIME" --synthetic-only
```

The probe accepts only the private `pam-vm` registration at `https://127.0.0.1:17671` with mTLS, the `default` workspace and the pinned VM driver. It accepts no sandbox name, attempt ID, image, script or payload from the command line.

## Interpret the evidence

1. The owner process reserves a fresh attempt ID. It verifies the sandbox identity, readiness, isolation policy, revision and empty provider list. It sends the assigned ID over a private pipe at the start of the execution request.
2. The parent checks that ID against the journal and live inventory before requesting cancellation. The owner must observe cancellation during the execution call. It deliberately exits before deleting the sandbox. This controlled interruption leaves the original journal and ownership record intact.
3. A fresh broker verifies that the same orphan still exists. It checks the recorded gateway, workspace, exact name, ownership nonce and immutable sandbox ID. It reconciles only that allocation. A partial inventory, a changed identity or an unconfirmed deletion prevents success.
4. The probe checks the complete inventory again after cleanup. A local replay challenge must be rejected by the permanent attempt reservation. The challenge cannot issue a second launch even if the reservation check regresses.

| Successful evidence | Meaning |
| --- | --- |
| `phase_at_cancel=executing`, `cancel_requested=true`, `phase=cancelled` | The broker entered the execution call and observed cancellation. |
| `orphan_observed=true` | The original owner exited while its recorded guest was still visible. |
| `cleanup=confirmed`, `active_after=false` | The exact allocation disappeared from inventory. This concerns only the drill guest. |
| `replay_blocked=true` | The same attempt ID could not run again in this private home. |
| `outcome=unknown` | The host cannot prove how far guest code ran. Cleanup does not settle the execution outcome. |

The report is unsigned synthetic evidence. It cannot verify physical overlay erasure, distributed fencing, loss of host storage, target effects or behavior of the Kubernetes sandbox controller.

## Handle interruption

A nonzero exit means the drill is incomplete. **Do not repeat the launch as a recovery action.** Each invocation reserves a new ID. Keep the original gateway and private home. If the owner has stopped, use the attempt ID printed to stderr. Inspect the local record first from `harness` with `RUNTIME` still set.

```python
import os
from pach_harness.cancel_probe import _Pilot, _options

attempt = input("Original synthetic attempt ID ").strip()
broker = _Pilot(**_options(os.environ["RUNTIME"], attempt))
print(broker.status())
```

After independently matching the ID to this drill, call `broker.reconcile()` in the same interpreter. It refuses to race a live owner. If the create reply was lost, the broker can return `cleanup=approval_required` with a candidate ID. Verify that candidate against the original gateway records and ownership before explicitly calling `broker.reconcile(adopt_id=verified_id)`. Never infer ownership from a name prefix. A missing candidate, scope conflict or unavailable gateway leaves the attempt unresolved. Do not remove either journal file to retry.

If this exercise started the gateway, stop its foreground process only after all attempts have been accounted for. Keep all private host files outside version control.

## Offline checks

```sh
python3 -B -S -W error -m unittest discover -s tests -p test_cancel_probe.py
```

The tests use an inert executable in a temporary private directory. They exercise the two-process protocol, delayed disappearance, an unrelated guest, identity replacement, replay and refusal of unsafe inputs without contacting a gateway.
