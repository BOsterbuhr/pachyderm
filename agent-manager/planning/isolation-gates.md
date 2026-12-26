# B29 dispatch isolation and recovery

**Hold release.** The [local pilot observations](../evidence/native-auth.json) now include mutual TLS for dispatch, native authentication, two Dex accounts, four scoped robot readers and two recovered dispatches. The [six-agent tree](../evidence/native-tree.json) ran with a scripted planner. These are synthetic, unsigned observations. Metadata remained visible to foreign users. [Six native write denials](../ops/observer-mutation.md) passed in a fresh project and [two PFS restores](../ops/restore.md) reproduced the original bytes. Whole-cluster recovery, independent model attribution and target effects remain unqualified.

## Evidence boundaries for the next rehearsal

- The [issuer](../ops/issuer-probe.md) validates each real subject before the manager and native read checks. The separate [rotation test](../ops/dex-rotation.md) starts a new issuer and leaves pilot keys untouched. Exercise revocation of a native session independently of the application policy.
- The [review service](../ops/view-service.md) rejected an authenticated peer in the wrong project, then denied a revoked certificate while the other reader continued. Chromium used public fixtures to exercise delayed responses. The [deployed browser](../ops/embedded-review.md) returned to Dex after a fresh session was revoked. Repeat during native project role removal.
- The [SQL adapter](../ops/manager-db.md) forced durable commits on connections configured for asynchronous writes. The [bridge](../ops/registration-bridge.md) used synthetic native commands and a real PostgreSQL server. The [native PostgreSQL trial](../ops/postgres-pilot.md) covered a worker and a single broker claim. Retain independent recovery watermarks before cutover. A mutually consistent rollback of every local record can still escape detection.
- The [drained upgrade](../ops/revision-probe.md) verified version history. Keep the extra job triggered by the changed spec separate from the new submission when counting effects.

## Test sequence

QA should run both tenant directions in isolated fixtures first. Give
`synthetic` and `peer` identical `project`, `dispatch_id` and `attempt_id`
values, distinct `input_commit` values and tenant-specific packet hashes.
Keep an independent answer key. Record build, scope, expected and observed
status, counts per tenant, pod identities and evidence gaps. Keep private
case files and credentials out of the report.

| Owner and test | Required observation |
| --- | --- |
| Platform and state, B06 | Register both. Require distinct stable reservations. Reject reuse of the same physical project and input pair. Check the primary PPS receipt bytes, job version, datum count and direct provenance before release. Peer reservation, delivery and claim counts stay at 1, 0, 0. |
| Identity, B07 | Swap tenants, projects and caller roles. Require HTTP 403. Swap reservation or delivery IDs inside an authorized claim and require 409. Verify no claim consumed. Revoke one observer and require 403 before and after replacement while an authorized read succeeds. A timeout proves nothing. |
| Recovery, B06 and B21 | Replace the pod after release and again after claim. Require new pod UIDs, the same PVC UID and ledger ID, stable receipts and a fenced previous writer. A lost claim reply without a trusted result leaves one consumed claim and an unknown outcome. |
| Assurance, B21 | In a separate case, journal the disposed sandbox receipt and drop the completion reply after commit. Reconnect with fresh manager credentials. Inspect first. Require one reservation, delivery, claim and matching completion, no second execution and no restored observer grant. Reject a conflicting receipt. |

## Operator and reviewer decisions

The [observer](../harness/pach_harness/dispatch_review.py) must inspect
afresh, without exposing credentials, payloads or another tenant's data. Show
`wait` before claim, `unknown / hold` after claim without completion and
`recorded / review` after completion. The capacity result `HOLD` is a separate
decision. On missing access, missing ledger, changed identity or inconsistent
evidence, tell the operator **“Hold this case. Preserve the original IDs.
Do not rerun.”** The recovery operator must confirm the old writer has
stopped before reconnecting. Only the authorized manager may
[reconcile](../harness/pach_harness/completion_journal.py) a matching private
journal against the original ledger. Never initialize a replacement ledger
for an existing case. Use the B02 rehearsal to verify the PFS data plane. Recover the manager ledger and identity state separately.

Design and market should compare 20 blinded cases against current logs
with independent change reviewers (M06). Include gaps, revocation and lost
replies. Require correct scope, source and next action in all 20, zero false
confirmations and at least 50% lower median review time. The status CLI alone
cannot establish source provenance. Require the read-only Console first.

## Release stops

Delivery withholds [B22 and B29](backlog.csv) on any missed check.
The [direct issuer checks](../ops/native-auth.md) exercise the selected Dex provider. The older embedded connector preflight checks a different configuration.
Require active native auth, verified issuer and audience, mapped principals,
direct foreign and sibling PFS and S3 denials, and revoked observer and
mutation denials before model testing. B22 requires a real model and an
unaffected ordinary pipeline. B29 also needs B26, B28 and all T01–T10 checks on
representative infrastructure with independent target counts. Keep external
writes disabled. B30 requires a separate decision.

Challenge the investment with the same cases and controls on SQL plus
versioned objects. Stop expansion if the simpler option provides equivalent
evidence at lower operating cost or the platform buyer declines a funded trial.
