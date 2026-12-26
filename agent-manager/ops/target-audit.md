# B15 · Reconcile the CHG-1842 target window

The [offline verifier](../harness/pach_harness/target_audit.py) reads two
independently signed, redacted exports. It has no target client, deployment
switch or authority to dispatch. The [tests](../harness/tests/test_target_audit.py)
generate both exports, two disposable signing keys and a local ledger. This
exercises the B03 input contract and B15 decision logic. Independent custody,
a live audit feed and completeness of that feed remain unverified.

For a signed approval on the optional PostgreSQL extension, see the
[settlement exercise](scale-settlement.md). It uses an independent database
login and retains the original dispatch history.

## Run from the repository root

Use Python 3.11 or later and OpenSSL. Run the synthetic cases without credentials.

```sh
cd harness
python3 -B -S -W error -m unittest discover -s tests -p test_target_audit.py -v
```

For a closed case, obtain the trusted ticket revision and audit export digests
from their respective owners over independent channels. Pin the exact bytes
for this run and interval. Keep each owner's public PEM file outside the
evidence directory. Never take the keys or expected digests from the bundle.
Keep private keys off the verifier, runtime and workers. From `harness`, run

```sh
python3 -B -S -m pach_harness.target_audit "$CASE" \
  --ticket-key "$TICKET_PUBLIC_PEM" --ticket-sha256 "$TICKET_SHA256" \
  --audit-key "$AUDIT_PUBLIC_PEM" --audit-sha256 "$AUDIT_SHA256"
```

The CLI is read-only. It prints a bounded JSON summary. Exit 0 means the two
exports reconcile, including a confirmed rejection. Exit 2 means hold. Treat
any other failure as a hold. No exit code qualifies the pilot or authorizes a
retry. The verifier cannot detect a stale pair if the caller also supplies
stale pins, or prove separate ownership from distinct keys alone.

## Exchange format

The ticket custodian supplies `ticket.json` and `ticket.sig`. The audit
custodian supplies `audit.json` and `audit.sig`. Each signature is a detached
binary OpenSSL SHA-256 signature over the exact UTF-8 JSON bytes. Each JSON
object permits only its listed fields, without duplicates. Use regular files
up to 1 MiB per JSON file, 1 KiB per signature and 16 KiB per public key.
All SHA-256 strings use lowercase hex.

- `ticket.json` has integer `schema` 1, `revision` (source revision SHA-256),
  `run` (32 hex digits), `request` (the exact [Scale](../harness/pach_harness/grants.py)
  fields and types), `window` and `expected`. A window includes UTC `start`
  and excludes UTC `end`. Use timestamps such as `2026-12-26T01:00:00Z`
  with optional fractional seconds up to microseconds.
- `expected` is null for a read-only run. For one attempted operation it holds
  `grant` (proposal digest), `attempt` (32 hex digits), `writer` (SHA-256 of
  the synthetic writer subject in UTF-8) and `auditID` (canonical lowercase
  UUID). This is a retrospective linkage to the pinned revision. It conveys
  no approval. The [gateway](stage-gateway.md) keeps attempt IDs local, so
  the source must establish the request-to-audit mapping independently.
- `audit.json` has integer `schema` 1, `ticket_sha256` over the exact ticket
  file, `cluster` set to `stage-01`, the same `window`, boolean `complete`,
  integer `lost` and `count`, and an array of at most 1,000 `events`.
  Cover every mutating request in the isolated target window, including
  denials, dry runs and unrelated actors. Never filter down to a known
  writer, ticket or attempt. Mark incomplete if the stream stopped, an
  exporter fell behind or any request remains outstanding.
- Each event contains consecutive `seq` starting at 1, unique `auditID`,
  `stage` set to `ResponseComplete`, `stageTimestamp`, `verb` (create,
  update, patch, delete or deletecollection), query-free `requestURI`,
  `writer`, `attempt` (null if unlinked), `body_sha256` over the exact
  request bytes, boolean `dryRun` and `responseStatus` containing just integer
  `code`. The exporter adds the sequence, digests, dry-run indicator and
  correlation metadata to a redacted Kubernetes response record. Remove all
  raw identities, bodies, query strings and credentials before signing.
  Synthetic subject hashes are unsuitable for private personal data.

## Interpret the decision

Only a complete, lossless window with a matching count, contiguous sequence
and unique response IDs can establish an outcome. Missing exports or invalid
signatures leave coverage unknown. Gaps and duplicates suppress counts.
`accepted_responses` counts non-dry-run 2xx responses. `unmatched_writes`
counts those outside the exact expected patch. Neither count proves readiness.

| Window | Target effect |
| --- | --- |
| Read-only expectation and no events | `no_writes` for this interval only |
| Exactly one matching patch, HTTP 200 | `applied` |
| Exactly one matching patch, HTTP 409 or 429 | `rejected` |
| Missing expected event, extra request, ambiguous status or failed check | `unknown` |

The patch must match the audit ID, attempt, writer, verb, scale path and
digest of the conditional UID, version and replica tests and replacement.
`target_health` stays `unknown`. Process logs, traces, debug dumps, a client
reply or a healthy workload cannot establish the outcome.

For a settled synthetic dispatch, the host may call `reconcile` with the same
path and keyword arguments, plus `grants` and `auditor`. It checks the
`shop`/`fixture` ledger, grant, run, attempt, writer and any reply or receipt
before calling [`SimulatedGrants.observe_settled`](action-recovery.md) for a conclusive response. The
ledger's false readiness flag means readiness remains unproven. Repeating an
identical receipt is idempotent. Hold on exceptions, conflicts or uncertainty.
Retain the original evidence and attempt for investigation. To stop using
this check, stop invoking it and leave unresolved intents on hold. Never
clear the ledger or replay a request to reconstruct evidence.
