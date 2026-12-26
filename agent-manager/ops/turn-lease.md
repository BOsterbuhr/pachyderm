# Fence companion turns across local workers

A trusted host can reserve a turn of the [companion simulation](controlled-steps.md)
before preparing a tool request. Independent manager processes share one private
SQLite database on the same host. Only one worker can commit the reserved turn.
All ten operations remain local simulations. This interface starts no listener
and grants no model, Pachyderm or deployment access.

## Bind a fresh run

Use a companion root submitted with the exact admission key, goal, budget,
tenant, project and revision. Register the intended tool scope before submission.
The trusted manager pins the actor assignments in the admission configuration.
Supply `leased=True` when creating the tree and on every reopen. Leave it out
for ordinary controlled steps. The existing HTTP step listener serves ordinary
trees and cannot drive a leased tree.

The Python call pattern below runs inside the trusted host. Supply an existing
absolute database path and the same trusted configuration used for admission.
The host must implement `verify(run_id, actor)` using a fresh authenticated
worker session. It must authorize the exact run and actor and return
`VerifiedWorker(steps.manager, worker_id)` only on success. Use a distinct,
stable identifier for each authenticated worker. For example, map a verified
certificate to an operator-pinned identifier. Never take the verifier, worker
identity or lease from model arguments. Keep the random grant token private.

```python
from uuid import uuid4
from pach_harness.controlled_steps import ControlledSteps
from pach_harness.turn_lease import VerifiedWorker

steps = ControlledSteps(path, run_id, revision, admission, create=True, leased=True)
grant = steps.claim("a1", verify, 0, seconds=30)
# The host retains the grant and the exact encoded Manager v1 step request.
reply = steps.step("a1", verify, raw, uuid4().hex, lease=grant)
```

Use `create=False` in the next process. A worker can abandon an unused
reservation with `steps.cancel(grant, verify)`. This leaves the same actor
and checkpoint available for a new generation. To cancel a branch, its
authorized ancestor must submit a normal `cancel_agent` turn. A review
with cancelled work stays incomplete. Companion suspension immediately
invalidates the outstanding grant and denies cached replies.

## Recover after interruption

- The lease lasts 1–300 seconds. Managers use the local system wall clock.
  They must trust the same time source. Clock jumps may advance or delay
  expiry. Stop work and reconcile after a clock discontinuity.
- If a worker exits before publication or loses the claim reply, let the
  lease expire. Another manager can reserve the same checkpoint at a higher
  generation. The old grant cannot publish, including after a restart.
- A successful operation or a rejected simulation charges one shared turn.
  Taking over an expired grant costs no extra turn. Rejection leaves the
  checkpoint unchanged and spends the grant. A corrected proposal requires
  a new grant and call ID. This accounting covers local simulated operations
  only. Never use these leases to authorize paid model calls or remote writes.
- If publication may have committed, reauthorize the original worker and
  send the identical request, call ID and grant with a fresh delivery ID.
  A committed grant can retrieve that exact outcome after expiry. Changed
  arguments, foreign workers, cancelled actors and suspended runs are denied.
  Treat unexpected conflicts as a hold. Never invent another call ID to
  recover an uncertain operation.
- Leased claims, cancellations and publications take an exclusive SQLite
  transaction before checking the clock. This waits for existing readers
  in rollback-journal mode. WAL readers do not block a writer's commit.
  Ordinary unleased turns keep their existing immediate transactions.
  Publication records the grant, call, event, tree and delivery together.
  The final expiry check runs just before requesting commit. If the check
  fails, the transaction rolls back. A storage sync, process pause or
  delayed reply can still cross the deadline after that check. Use the
  original grant and call to reconcile an unconfirmed outcome.

## Upgrade and rollback

Stop writers and back up the private database before upgrading. Use the
[ordinary schema upgrade](controlled-steps.md) first for a version 1 file.
The first leased binding adds the `turn_leases` table, its one-open-turn
index and five triggers within schema 2. Ordinary trees can coexist in the
same file. No existing run changes mode. The admission prefix excludes
older step writers, and a trigger rejects an unfenced call. A leased
reopen checks the exact extension definitions. The tree checkpoint hash
pins the latest grant and each committed grant alongside its original
call. The manager reads at most 100 logical calls and uses an indexed
lookup for the latest generation. It does not audit every old abandoned
reservation. Closed grants cannot be reopened or deleted by ordinary SQL.

The earlier experimental lease format lacks these checkpoint pins.
Preserve it for independent reconciliation. This version refuses to
adopt those leased runs. Use a fresh admission for new work.

For rollback, stop every writer, preserve the database and reconcile
intervening work before restoring an older backup. Do not drop the lease
tables, clear the prefix or restore a stale copy to recover a turn.
A consistent rollback of the entire database can erase the latest fence.
This exercise provides no independent recovery watermark, distributed
clock guarantee or multi-host failover.

## Verify without a cluster

From `harness`, run the following.

```sh
python3 -B -S -W error -m unittest -v tests.test_turn_lease
```

Two spawned Python processes each open an independent manager. The test
supplies synthetic identities and advances a shared test clock across the
expiry boundary. It checks exclusive claim, takeover, stale and foreign
worker denial, one child after reply recovery, two delivery records and
suspension by a third manager. A separate case waits for real wall-clock
expiry after the first worker exits. A held read transaction delays claim
and blocks publication past expiry. Selective restore tests cover lost
grants, reopened cancellation and changed worker identity. Other cases
exercise six actors over 22
turns, branch cancellation, all ten tools, validation rollback and the
read-only companion review.
