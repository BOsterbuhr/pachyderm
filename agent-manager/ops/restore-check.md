# B30 · Offline backup and revocation rehearsal

**Staging remains on HOLD.** This exercise establishes whether two sets of synthetic SQLite backups match the latest known state. A match allows inspection only. The command has no deployment, replay or approval path.

## Run locally

From the Agent Manager repository root, use Python 3.11 or newer.

```sh
cd harness
python3 -B -S -W error -m pach_harness.restore_check
python3 -B -S -W error -m unittest discover -s tests -p test_restore_check.py -v
```

The command accepts no input paths or credentials. It creates temporary source, backup and restore directories, uses SQLite's backup API for both copies, and removes the fixtures on exit. The source writers pause at each backup boundary. Four separate SQLite backups provide no atomic snapshot across active writers.

A successful rehearsal exits zero and reports `stale_restore=rejected`, `current_restore=verified_read_only`, `unknown_attempts=1`, `external_writes=0` and `decision=HOLD`. A failed check exits nonzero. Keep work stopped in either case.

## What the check proves

The first backup contains two unexpired synthetic approvals, a released delivery and a queued child with a reserved turn. The controller then simulates a lost reply, suspends the root run, cancels the tree and consumes the delivery. It retains the resulting identities and logical fingerprints in memory outside both backup sets. The second backup captures this later state.

| Domain | Required evidence on the restored copy |
| --- | --- |
| Grants | Same tenant, issuer and suspended run. The unused approval is revoked. The consumed approval retains its exact unresolved attempt. |
| Dispatch | Same pinned ledger at writer generation 2. The event sequence ends with claim 4, with the acknowledged reservation and delivery. There is no completion. |
| Queue | Checkpoint 2 and turn generation 2 retain both cancellations. No lease remains. |
| Calls | The same attempt has an intent followed by an unknown outcome at sequence 2. There is no successful receipt. |

Each restore opens with SQLite read-only and query-only settings. Verification checks database integrity, foreign keys, the recorded acknowledgments and a SHA-256 fingerprint over each logical dump and its database version identifiers. A missing, mixed, stale or altered ledger rejects the entire set. Uncertainty stays visible. The verifier never retries a call or instantiates a writable service on a recovered copy.

## Remaining recovery gates

The in-memory controller models a separate trust source only for this exercise. A real recovery needs fresh authenticated watermarks retained independently from all restored storage. An operator must fence every old writer, reconcile the claim and unknown attempt with independently held destination evidence, and keep pending permissions disabled until fresh authorization. Comparing an old backup with metadata restored alongside it cannot establish freshness.

This check leaves [B02 and B30](../planning/backlog.csv) open. It does not restore Pachyderm metadata or object chunks, qualify volume loss, establish independent custody, or authorize the staging canary. The [retained-volume exercise](recovery.md) covers a separate failure mode.
