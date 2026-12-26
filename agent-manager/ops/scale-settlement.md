# B26 · Independent review of an uncertain scale request

A worker can send a request and lose its reply. Preserve that uncertainty.
A separate auditor can later record a response from signed evidence. The
review never changes the worker history or grants another attempt.

The [signed approval exercise](signed-scale.md) uses one synthetic change.
The [settlement exercise](../core/tests/scale_settlement.py) continues from
the same delivery in a disposable manager database. No real cluster receives a
scale request. The audit exports are generated locally.

## What a reviewer can conclude

| Presentation | Meaning | Required action |
| --- | --- | --- |
| `unknown` | No conclusive response is available for the current evidence. | Keep the original attempt on hold. |
| `applied` | One matching response-stage record reports HTTP 200 for the exact conditional patch. | Check target readiness independently. |
| `rejected` | One matching record reports HTTP 409 or 429. | Retain the rejection. It grants no retry. |
| `conflict` | More than one distinct valid observation exists. | Preserve all records and investigate. No single result can be selected. |

The original worker state remains `unknown` even after a decisive observation.
Neither the worker state nor the review grants a replacement. An `in_flight`
delivery, including one with an expired lease, is ineligible. This path
does not prove that a delayed writer has stopped.

## Who does what

1. The operator supplies the exact original approval bytes and detached
   signature, the [signed ticket and audit exports](target-audit.md), the
   current SHA-256 pins for both exports and three distinct trusted public
   keys. Obtain pins and keys independently of the bundle. Preserve the
   originals and any competing versions under separate custody.
2. The auditor calls [ScaleAuditor.observe](../harness/pach_harness/postgres_settlement.py)
   for the original delivery. The [evidence verifier](../harness/pach_harness/scale_evidence.py)
   checks the historical signatures, request, run, writer, attempt, audit
   event, conditional body and completeness of the closed window. It rejects
   missing, extra, duplicate, ambiguous and unmatched records.
3. The [database](../core/migrations/settlement.sql) checks the original
   project, run revision, envelope digest, call, approval, epoch and expiration.
   The recorded start must use the same fence, holder and lease as the
   original attempt and fall within the signed validity period. The closed
   audit window must include the start and the matching response in order.
   Approval expiration after the start does not erase history.
4. Use `review_current` for presentation. It checks the authorized project's
   historical record, verifies the supplied current export and checks for a
   concurrent observation before returning a decisive result. `read_outcome`
   gives a historical snapshot only. A newer incomplete or different export
   can yield an unknown current review while an earlier observation remains
   recorded. The host must independently establish which pins are current.
5. If the audit commit acknowledgement is lost, inspect the same delivery.
   Resubmitting the identical verified evidence is idempotent. A different
   valid observation permanently yields conflict, even if an earlier
   successful export is resubmitted. The review returns no decisive details
   in conflict. Never resend the scale request to resolve an audit problem.

## Reproduce the check

Run the [isolated Docker procedure](suspension.md#repeat-the-checks) on a
clean checkout. The runner installs the optional settlement extension after
the scale extension. It provisions a separate `shop_auditor` login without
tenant mapping or role membership. The only manager function granted to
that login is `scale_observe`. It cannot inspect manager tables directly.
The dispatcher cannot record observations. The manager checks project
access in the host before returning evidence to a reader.

Require a zero exit and compare the output with the [recorded result](../evidence/scale-settlement.json).
The [transaction tests](../core/tests/settlement_races.py) verify login
boundaries and that two racing observations both roll back without becoming
visible. The signed trial then commits one observation, drops the reply,
rejects a stale transaction and confirms that a conflicting observation
survives repeated reads and evidence replay. The final delivery history must
still be queued, leased, in flight and unknown, with one in-memory callback.

Both database identities map to a single operating-system user in this
fixture. One process controls the disposable signing keys. The trusted
auditor is responsible for signature verification before submitting the
pins to SQL. Separate database permissions cannot establish external
custody, target log completeness or independent operator identity. Verify
those conditions, destination write counts and recovery on different hosts
before a live acceptance decision.
