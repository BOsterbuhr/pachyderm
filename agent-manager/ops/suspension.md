# B24 · Suspending an agent and its descendants

Suspending a run stops new work on that run and every descendant. Work that
has already crossed the durable start boundary can still have an effect.
Review it separately. An empty report says nothing about already completed
work.

| At the time suspension commits | What a reviewer should expect |
| --- | --- |
| Queued or leased, with no durable start | The delivery is revoked. The old worker cannot start it, even after resume. |
| Started with no final result | The report lists the delivery as `in_flight` or `unknown`. Never resend it on lease expiry. |
| Completed | The recorded result remains in history. Suspension does not undo an effect. |
| A descendant has its own hold | Releasing the ancestor leaves that hold in force. |
| Another branch is still active | Its approvals remain valid. A contending worker may have to acquire a new transaction. |

## Manager database

The [extension](../core/migrations/suspension.sql) is optional on the
[dedicated manager database](manager-db.md). Use a fresh disposable installation
of version 2 with dispatch, dispatch import and control. Apply the extension
once, with clients stopped. It checks and replaces two constraints while
holding an exclusive lock on the outbox. Never install it in pachd's database.
Ordinary runs keep their existing behavior. There is no retroactive enrollment.

The trusted host uses [PostgresSuspension](../harness/pach_harness/postgres_suspension.py).
The tenant login determines database visibility. The host verifies the manager
principal and project. Keep the login private to the host. SQL access within
a tenant cannot replace those project checks.

1. Use `open` to create a root. Pass its run ID as `parent` when opening a
   child. The parent is permanent. Each tree allows 256 runs and 32 edges
   from root to leaf.
2. Capture `status(principal, run_id).epoch_id` when requesting independent approval.
   Bind it to the exact run, call, payload digest and approval ID. Verify the
   issuer, identity, current authority and expiry before calling `authorize`.
   SQL consumes a reference and checks its binding. The synthetic trial supplies
   those references directly.
3. Call `suspend` and retain the returned `status.hold_id` with the decision.
   The report includes unresolved work in the subtree. Repeating a pause on
   the same active local hold preserves its ID. An inherited hold can block a
   run without giving it a local ID.
4. To release that hold, call `resume` with the saved ID. A stale release
   cannot clear a later hold. Both changes rotate the approval epoch of every
   affected run. A new dispatch needs a fresh call and approval. Never attach
   a new epoch to an old approval.
5. If a commit reply is lost, inspect status and the original delivery.
   Do not substitute the most recent hold ID for a missing one. A delayed
   pause after release can create another hold. Keep ambiguous decisions
   pending for review.

A root row serializes admission, lease, start and hold transitions. A worker
that already locked a delivery fails immediately on a contended root.
Serialization conflicts abort the transaction. Reconcile before deciding
whether to retry. A started delivery may record a result within its original
lease. Once the lease expires, inspect the event history and preserve any
unresolved attempt for independent reconciliation.

## Local gateway exercise

[SimulatedGrants](../harness/pach_harness/grants.py) uses a separate private
SQLite file for one tenant and issuer. Stop old writers before opening an
older ledger with this version. Existing standalone holds are preserved.
The controller must `bind_child` before the child's first proposal. Save
`local_hold(controller, run)` when the local decision is made. For linked
runs, release with `suspend(controller, run, False, expected_hold=hold_id)`.
Standalone runs retain the older unconditional release interface.

The [six-run test](../harness/tests/test_suspended_gateway.py) passes through
the [simulated gateway](stage-gateway.md). Its conditional patch stays in
memory. Even a simulated 200 reply leaves the attempt unresolved pending
independent evidence. A lost reply blocks another attempt for that fixture,
including a request from a sibling.

## Repeat the checks

On Docker Desktop for Apple silicon, use a clean checkout, the pinned local
images from [the runner](../core/tests/postgres-containers.py) and the three
hash-checked wheels in `$runtime/pydb` listed in
[postgres_config.py](../harness/pach_harness/postgres_config.py).
Run from the manager repository root with the private runtime directory.

```sh
runtime="$PWD/.runtime"
python3 -I -B -S core/tests/postgres-containers.py "$runtime"
```

The runner uses committed sources, two disposable containers with networking
disabled and a private Unix socket. Compare the output with the
[recorded checks](../evidence/subtree-suspension.json). Require a zero exit
and all markers. Running only `bash core/tests/manager-db.sh` omits the
client and subtree race checks.

The database fixtures are disposable. Discard them after the exercise.
There is no in-place downgrade. For a retained test ledger, quiesce writers,
preserve outstanding attempts and restore a matched version of the application
and data. Never resume from a backup that could have lost a spent approval.

## T08 still open

Both exercises ran on one host. The manager and the SQLite fixture have
separate transaction boundaries. They do not coordinate one live action.
The next test needs an independently verified approval tied to the same
durable effect across controllers, including replacement call IDs. Repeat
worker loss and recovery on separate hosts with independent audit evidence.
No cluster, staging gateway or external action is enabled by these results.
