# Reassemble a host event sequence offline

Run the checks from `harness` with Python 3.11 or later.

```sh
python3 -B -S -W error -m unittest tests.test_event_ingest tests.test_event_ledger
```

The tests pin the published [HOLD](../evidence/host-hold.json) and [PASS](../evidence/host-pass.json) files, wrap their eight events each in [Manager v1](envelopes.md), and simulate separate authenticated coordinator and capacity producers. The file digests check fixture consistency. The identities and deliveries are synthetic.

## Trusted host inputs

Construct one `pach_harness.event_ingest.EventIngest` per run. Supply `tenant`, `project`, `run_id`, the independently known final count `expected`, ordered `assignments` and the trusted `authenticate` callback. Keep these inputs outside the producer interface. Never derive the expected count or assignments from arriving messages.

Each `Assignment` pins the run, sequence starting at 1, host step ID, full native manager or worker principal, actor, tool and SHA-256 of the canonical **whole v1 envelope**. Use the host’s `_step_id(run_id, actor, seq)` and UTF-8 JSON with sorted keys, compact separators and `ensure_ascii=False`. This interface covers tool events. Legacy bare store rows remain readable through the offline decoder alone.

Call `ingest(credential, step_id, raw)` once per delivery. The host callback must authenticate the credential and check current authorization for the supplied keyword arguments `tenant`, `project`, `role`, `run_id` and `step_id`. It must return the verified `native_identity.Principal` or deny access. Every known step, including a retry, requires this check.

An accepted event returns `True`. Resending its exact bytes returns `False`. A changed payload, differently serialized retry, foreign producer, malformed timestamp or reversed chronology raises an exception and leaves coverage unchanged. Send UTC timestamps with seconds and optional microseconds, ending in `Z` or `+00:00`. Equal timestamps are allowed. Treat any rejection as a separate incident.

## Interpret the report

`report()` returns ordered sequence numbers, gaps including the missing tail, and the largest contiguous prefix. `out_of_order` retains the numbers that arrived ahead of missing predecessors, even after recovery. Completeness describes accepted coverage only. A complete history of claimed success still has `target_effect=unknown`.

## Preserve a run across restarts

[EventLedger](../harness/pach_harness/event_ledger.py) wraps the same
validator for one trusted local run. Keep the ordered assignments and final
count independently of the database. Store only approved public fields and
producer identities in the manifest and event envelopes. Pass credentials
only to `ingest`. Keep the database private and outside Git.

Provide an absolute file path in an existing 0700 directory owned by the
host account. The host creates the 0600 SQLite file exactly once. On every
later open, provide the same independent manifest and a current trusted
authenticator. The example assumes the host has already constructed
`options` with the six inputs listed above.

```python
from pach_harness.event_ledger import EventLedger

ledger = EventLedger(path, initialize=True, **options)
accepted = ledger.ingest(credential, step_id, raw)

# After restart, omit initialize. No original credential is needed to report.
reopened = EventLedger(path, **options)
coverage = reopened.report()
```

Every new arrival and retry must pass the live authenticator. Under a
SQLite write lock, the ledger replays the previous deliveries, checks
chronology and duplicates, and appends only a new acceptance. Each row
retains the original bytes, wire digest, step ID and arrival ordinal.
Replaying in ordinal order preserves earlier out-of-order arrivals even
after the gaps close. Historical replay checks the stored bytes against
the external assignments. It cannot renew access or independently prove
who presented a credential. Only the trusted host can read the report.

A missing database, changed manifest, unsupported schema, altered wire
digest or broken arrival sequence blocks recovery. Preserve the case and
investigate. Do not initialize a replacement to clear a failure. Recover a
consistent backup and compare against an independent high-water mark before
resuming. The ledger checks local integrity and its recorded maximum
ordinal. It cannot detect rollback of the entire SQLite file or prevent
changes by an administrator. The tests use simulated producer identities.
A deployed transport and independently collected producer evidence remain
unverified.
