# Signed approval for a single simulated scale change

**Scope** · B23 through B26 on a disposable manager database. This is an
offline check for CHG-1842. It has no Kubernetes client, deployment switch,
real target or production identities. Staging stays blocked.

The [signed trial](../core/tests/scale_controller.py) uses two controllers
with separate connections to the same PostgreSQL server. Both have a trusted
host and a shared synthetic tenant login. A second project participates in
the [race test](../core/tests/scale_races.py). None of these exercises
establishes a live user's authority or a destination write count.

## How one change is identified

The [database extension](../core/migrations/scale.sql) reserves one row for
the entire `shop` fixture. The only supported effect is to conditionally scale
`stage-01/shop/cart` from three replicas to five with UID `U1` and resource
version `R1`. The host enforces that request exactly. The model cannot choose
a key to make the database treat the same effect as new.

| Decision | Required checks | After a lost response |
| --- | --- | --- |
| Admit a request | Verify the canonical request, current roles, signature and run epoch. Check the manager's project and reserve the single slot in the same transaction as enqueue. | Inspect the original call. An exact retry before expiry can return its binding while the epoch is current. |
| Reject a substitution | Match the original signed request and delivery before revoking unused work. | Check whether revocation committed. Never assume it did. |
| Start a delivery | Match the signed bytes to the stored binding. Require a valid lease and unexpired approval. Commit the start before the callback. | Treat a durable start as potentially sent. Do not replace it. |
| Report a result | Check the original delivery ID after any uncertain commit. | A missing reply, expired finish or unverified response requires independent reconciliation. |

The approval binds the tenant, issuer, project, run, call, approval ID,
epoch, requester, approver, writer, validity window and every field of the
typed request. [ScaleVerifier](../harness/pach_harness/scale_approval.py)
pins a named P-256 public key supplied by the host. It uses OpenSSL to verify
the detached signature over canonical bytes. The active role map and clock
are host inputs. The three subjects must be distinct. The approval lasts
at most 300 seconds. Both host and database check time.

[PostgresScale](../harness/pach_harness/postgres_scale.py) refuses ordinary
outbox deliveries, even with an identical payload digest. The gateway checks
the run and current authority again after the start commits. A failed final
check can leave an uncertain delivery with zero sends. A simulated HTTP 200
can also leave an uncertain result. Neither outcome proves a target change.

## Recovery

- Preserve the exact signed input, the original run and delivery IDs, and the
  trusted verification key in the operator's evidence system. The manager
  stores the envelope digest and binding. The digest alone cannot reconstruct
  the approval.
- On `ReconciliationRequired`, use `delivery_id` on the exception to inspect
  that delivery. If the result is unavailable, fail closed. Do not create a
  replacement under a different run, project or call.
- Only a terminal pre-start revocation frees the slot. A verified substitution
  or [subtree suspension](suspension.md) can revoke queued or leased work.
  Expiry alone never frees it. Resume does not restore spent approvals.
  A correction requires a fresh call, approval and envelope.
- After a durable start, the slot remains occupied, even after an unknown
  result or a recorded completion. This rehearsal provides no operator reset,
  live settlement or automatic retry. The earlier [SQLite gateway](stage-gateway.md)
  and its reconciliation ledger are separate.

The [independent review rehearsal](scale-settlement.md) adds a signed
response record to an uncertain delivery. It never reopens the slot.

## Run and inspect

Use the [isolated Docker Desktop procedure](suspension.md#repeat-the-checks)
from a clean manager checkout. It applies version 2, the optional dispatch
and control extensions, suspension and finally `scale.sql` to a fresh
database. It provisions the synthetic tenant, uses a private socket and
generates a disposable signing key. The containers have networking disabled.
Never apply these fixtures to the live pilot or to pachd's database.

Require a zero exit and all markers in the
[recorded result](../evidence/signed-scale.json). In particular, the second
controller must see a committed start, the first controller must report the
original delivery ID despite two lost acknowledgements, and a newly opened
connection must still see the unresolved result. The test checks exactly one
in-memory patch with the expected conditional operations.

Before any staging decision, establish independent signer custody, live
identity and role withdrawal, multi-host recovery, effective target and mesh
policy, and independent target audit and settlement. A fresh test database
is suitable for repeating the rehearsal only. Replacing a retained ledger
could lose a spent approval.
