# Prepare public child reports

This policy covers the [child handle ledger](child-handles.md) and the synthetic
capacity exercise. The Python host chooses the actor and validates its current
session. Give the host reviewed public measurements. Keep credentials and
customer material out of the entire workflow.

```python
from pach_harness.report_policy import prepare_report

body = prepare_report({"additional_replicas": 3, "cpu_per_replica_m": 250,
                       "private_note": "Synthetic draft annotation"})
assert body == b"Capacity: 3 requested replicas at 250m each need 750m.\n"
reservation = handles.reserve(caller, actor, body)
```

Use exactly one row of the following table. Supply integers in millicores
for all CPU fields. The host computes the total.

| Public fields | Accepted measurements |
| --- | --- |
| `additional_replicas`, `cpu_per_replica_m` | 1–16 replicas, 50–2,000m in 50m increments |
| `free_m` | 0–8,000m in 25m increments |
| `quota_m` | 0–8,000m in 25m increments |

The optional `private_note` is a string of at most 4,096 characters. The
projector discards the entire note before rendering, hashing or charging
bytes. Other fields, arbitrary prose, caller-supplied paths and precomputed
totals fail validation. Dropping an annotation does not sanitize the caller's
input, memory or logs. Never log the original request.

Only a new reservation permits upload. Write the exact returned public bytes
to the reserved repository and `/report.md`. Record the input commit before
upload. Verify the finished commit, single file, path, length and SHA-256
through the trusted native reader. Pass those exact readback bytes to
`handles.confirm`. An identical public retry, including one with a different
discarded note, keeps its original handle and charge. Never repeat an
uncertain upload. Hold it for reconciliation against the pinned commit.

## Compatibility and rollback

Stop every pre-B11 writer and back up the closed ledger before opening it.
New ledgers use SQLite `user_version=2`. The first reopen of a version 1 file
checks the original manifest, schema, charges and every receipt under one
writer lock. Only a fully validated ledger advances to version 2. The rows
stay unchanged. Older writers then refuse access. Never mix versions or
manually reset the version. A pre-existing upload may still be in flight,
so reconcile pending entries before admitting new work.

Direct callers of `reserve` and `confirm` face the same closed set of approved
public bytes. The existing pilot reports retain their exact digests. Every
transaction checks stored sizes and digests against the 1,282 allowed reports,
including earlier pending and confirmed entries. An unsupported historical
record blocks that ledger. Preserve the ledger, native evidence and original
charges for operator review. Do not edit entries, reset the run, or downgrade
a live writer to accept unreviewed bytes. For rollback stop publication and
keep access restricted until the original evidence has been reconciled.

The policy verifies form and limits, leaving factual review to the operator.
It applies at the child ledger. Direct native credentials, Studio publication
and the older `PilotTree` path through `LivePach.put_evidence` bypass this policy. Historical copies can remain
readable in PFS. Retention and deletion still require independent checks.

From `harness` run the offline tests with the following command.

```sh
python3 -B -S -W error -m unittest tests.test_report_policy tests.test_child_handles tests.test_child_probe
```
