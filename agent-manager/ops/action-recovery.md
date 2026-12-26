# B26 · Recover one simulated scale attempt

Keep staging disabled. The [gateway](stage-gateway.md) sends only to a trusted
in-memory callback. The [recovery tests](../harness/tests/test_action_recovery.py)
use a disposable SQLite ledger, synthetic identities and two temporary signing
keys. From the repository root on a local POSIX filesystem with Python 3.11+
and OpenSSL, run

```sh
cd harness
python3 -B -S -W error -m unittest discover -s tests -p test_action_recovery.py -v
```

## Recovery procedure

1. Stop delivery. Keep the original ledger, attempt ID, signed exports and
   externally supplied pins together with the investigation record. Never
   submit another request to find out whether the first succeeded.
2. Use the [target window verifier](target-audit.md) to check the two signed
   exports. Its CLI reads only the supplied evidence. A ledger-aware decision
   also needs the trusted host to call `reconcile` with the original
   `SimulatedGrants` instance or a reopened copy of the same file and an
   independent synthetic auditor.
3. Resolve the attempt according to the result below. Inspect the original
   receipt and any `conflicting_status` via `SimulatedGrants.inspect`. A
   receipt records a response only. Readiness remains unverified.

| Observation | Ledger decision |
| --- | --- |
| Callback still active or evidence missing | Hold. Recheck the same evidence after delivery settles. |
| Writer exited during dispatch | Keep the committed attempt unknown until a matching signed response arrives. |
| Client reply differs from the signed response | Hold. Investigate the mismatch before accepting any corrected evidence. |
| Matching signed 200 | Mark applied and keep all further dispatch blocked. |
| Matching signed 409 or 429 | Mark rejected. Revoke competing pending and approved requests. A new simulated attempt needs a fresh proposal and independent approval. |
| Repeated identical evidence | Preserve the first decision without revoking later approvals. |
| Two conclusive signed responses disagree | Preserve the first receipt and the contradictory status. Hold all dispatch on this single-ticket ledger, including after restart. Replaying the earlier export cannot clear the conflict. |

## Limits and rollback

[SimulatedGrants](../harness/pach_harness/grants.py) takes an exclusive
advisory lock on a sibling file ending in `.writer` from before consumption
until the callback exits and any reply is saved. A process exit releases
the lock. The durable intent survives. Signed settlement takes a shared lock
and checks the receipt and reply inside one SQLite write transaction.
Inspection and suspension remain available. The direct `observe` callback
remains a trusted test interface for injected events and cannot verify signatures.

Use one private directory, one ledger for this ticket and conditional target
version, and the same implementation in every participating process. Never
unlink the lock file or swap the ledger during use. To stop the exercise,
stop the callers and preserve the ledger. Older binaries ignore the added
`grant_conflicts` table and must stay disconnected from this ledger.

These tests establish local behavior only. They cannot establish independent
source custody, complete target coverage, proxy retry settings or distributed
fencing. A real destination still requires separate authorization and measurement.
