# PostgreSQL registration handoff

[RegistrationBridge](../harness/pach_harness/registration_bridge.py) is an
opt-in, single-writer exercise for the synthetic capacity review. The host
uses the existing registration client and broker checks. Historical dispatch
ledgers, the deployed listener and native Pachyderm tables stay unchanged.
The bridge starts no service and accepts no untrusted requests.

## What the host persists

1. Create a fresh private case with `RegistrationBridge(case, store, ledger_id,
   initialize=True)`. Supply an absolute path under a trusted directory,
   an independently retained random 32-hex ledger ID and a
   [PostgresStore](manager-db.md) for tenant `synthetic` and the exact
   project. Reopen with the same arguments and omit `initialize`. Close
   the previous instance first. Never initialize over a missing ledger.
2. Give the provisioned `RegistrationPach` client `manager=bridge.manager`.
   `bridge.submit(pach)` exclusively records the start before opening a PFS
   commit. Its before-upload hook saves the binding and canonical packet.
   It commits `pam.open_run` with the dispatch UUID as request key and
   the hash of that record. The private case retains the full bytes.
   The local DispatchStore then binds the same task before the single
   replacement of `/task.json`. No PostgreSQL delivery exists at this point.
3. After the worker registers, `bridge.verify(pach)` checks the exact input,
   pipeline revision, job, counters, output receipt and direct provenance.
   The host saves `native.json` before the idempotent SQLite release and
   `release.json` after checking the reservation and native delivery IDs.
4. `bridge.execute(fresh_reader, shell, worker_uuid)` requires a fresh
   registration client bound to this bridge. It rechecks the PostgreSQL
   intent and the native evidence against the unclaimed SQLite release.
   It can recover a lost release reply from the retained native proof.
   Only then does the host enqueue one PostgreSQL delivery. Its call UUID
   is the registration attempt ID, its payload digest pins the full release
   proof, and its delivery UUID is distinct from the SQLite release ID.
   The detached native record must match the release exactly after removing
   only the release's delivery ID. The native record cannot supply an ID.
   The enqueue statement checks the original tenant, project, run UUID,
   request UUID and hash in the same transaction. A reconnected database
   missing that intent cannot create a replacement run or queue work.
5. The callback verifies the in-flight delivery before the broker consumes
   the SQLite claim. The host saves the execution receipt, checks its exact
   identity and ledger completion, then records its digest in PostgreSQL.
   A confirmed execution records the synthetic HOLD decision. It grants no
   authority to change capacity.

## Recovery limits

`bridge.status()` requires matching records in both databases and the
private case before reporting confirmation. A missing upload stays on
`upload_hold`, even when a PostgreSQL intent exists. Missing proof, delivery
or execution records also keep the case on hold. Treat a read error or
mismatch as a hold. Inspect the pinned input by commit ID and preserve the
records. Never repeat an upload, mint a new key or start another execution
to resolve uncertainty. A consumed claim or existing `delivery.json` blocks
another attempt. The case and both stores commit separately. The bridge
cannot recover deleted evidence or detect coordinated rollback of all three.

## Verify without external services

Run the offline tests from the harness directory.

```sh
python3 -B -S -W error -m unittest discover -s tests -p test_registration_bridge.py
```

For real SQL, follow the [disposable sidecar procedure](manager-db.md#rehearse-with-two-authenticated-logins).
Use the full harness directory including the bridge and native command
fixtures in the Python container. The shell runner adds a local
`tenant_synthetic` login. The test checks the committed pin from another
session before the first simulated upload. Mismatched run IDs, request IDs
and digests must leave no queued delivery. It reopens both stores, verifies
one completed attempt, rejects a duplicate, and checks that an interrupted
upload creates no eligible delivery.

The isolated PostgreSQL 13.6 and Python 3.12 exercise passed with
`registration bridge verified` and both database checks. PFS, PPS and
OpenShell commands were simulated. No native deployment, worker endpoint,
model invocation, production migration or failover was exercised.
