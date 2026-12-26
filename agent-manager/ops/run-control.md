# Local run and revision control

[RunControl](../harness/pach_harness/run_control.py) is the B08 control service
behind the companion transport. It persists local decisions in SQLite and
never starts a worker, contacts Pachyderm or passes credentials to an agent.
The [step service](controlled-steps.md) can store one simulated tree per
admitted root in this ledger. The native dispatch database and the
[B06 PostgreSQL rehearsal](manager-db.md) remain separate.

## Trust boundary

Use an absolute file path in a private operator-owned directory (0700) on
local storage. The service creates a 0600 file, checks its identity and
database version, and opens a short transaction for each operation. Use the
same file for every local manager. Do not substitute an empty database when
recovering. Stop traffic and reconcile missing or rolled-back state with
independent evidence before accepting more work.

The transport must authenticate the peer and supply a fresh
`native_identity.Principal` on every call. Never deserialize this object from
a request body. A manager has control over its mapped tenant and project.
An observer can inspect the same scope and read redacted exports. Workers
cannot invoke the service. Unknown and out-of-scope run IDs both return
`denied`. Only fixed `ControlError` codes belong in error responses. Treat
storage errors as an unavailable service and keep internal details private.

| Transport operation | Result |
| --- | --- |
| `submit(principal, key, goal, revision, budget)` | Create a root or return the matching run. A changed request under the same project key conflicts. |
| `inspect(principal, run_id)` | Return only run ID, revision, state, original budget and remaining units. |
| `suspend(principal, run_id)` | Suspend the active branch in one transaction. Repeating the suspension has no further effect. |
| `export(principal, run_id)` | Add a status of `pending` until completion, then `ready`. This is an unsigned summary. |

Use a stable 1–64 character request key beginning with an ASCII letter or
digit and containing letters, digits, dot, underscore or hyphen. Use a
printable nonblank goal of up to 500 UTF-8 bytes and a lowercase SHA-256
revision pin. Submission stores a hash of the request. Binding the root to
the step service also stores the goal in plaintext. Keep a trusted copy of
the original goal and revision material.

## Host-only decisions

Register a custom tool list before submission if needed. For a bound root,
use Manager v1 steps for child creation and completion. Steps 2–5 below
describe the separate local attempt workflow for unbound runs.

1. Use `register_revision(principal, pin, tools)` to bind an immutable tool
   list in a project. Use `revision(principal, pin)` to read it. When absent,
   first submission pins a local default of completion, spawning, list,
   agent inspection, PFS read and PPS inspection. Every list includes
   `complete`. A pin identifies external material supplied by a trusted
   caller. The ledger does not download or verify that material.
2. Use `delegate(principal, parent, key, goal, revision, tools)` to spawn a
   child. Its effective tools are the intersection of its parent's scope,
   its revision and the requested list. Each parent needs `spawn_agent`.
   The maximum depth is three below the root, with ten agents per tree.
3. Every new child and logical attempt consumes one shared unit from the
   initial 1–100. Submit a local attempt with `attempt(principal, run_id,
   key, operation, payload_sha256)`. Repeating the same run key and
   payload returns the same attempt ID. A changed operation or payload
   conflicts. Keep enough units for each final completion.
4. Claim that ID with `claim(principal, run_id, attempt_id, worker)`.
   The 30-second lease carries a generation. Reclaiming expired local work
   increments the generation without spending another unit. Only after
   independently verifying a result may the trusted manager call
   `publish(principal, run_id, attempt_id, worker, generation, receipt_sha256)`.
   Suspended runs, expired leases and stale generations cannot publish.
5. A `complete` attempt requires all direct children completed and every prior
   attempt resolved. It closes admission to new work. Only publication of
   its receipt completes the run. A suspended child keeps the parent pending.

The service uses the local clock and SQLite write locks. There is no resume
or remote revocation mechanism. Never use an expired lease as permission
to repeat an external effect. Connecting this ledger to verified native
receipts, a durable dispatch outbox and multi-host recovery remains separate
work. To stop this pilot, stop the companion and any step listeners and
retain the private ledger for review.

From the harness directory, run the two-client tests without a network.

```sh
python3 -B -S -W error -m unittest discover -s tests -p test_run_control.py
```
