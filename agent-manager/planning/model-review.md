# B22 operator checklist

**Hold the pilot release.** The operator session exercised two synthetic
eight-turn reviews through [host_step](../ops/host-step.md). The host model
proposed steps. The host controlled tools and credentials. The CLI used no
inference API key and cannot attest who authored a proposal. The cases were
known in advance. Neither outcome grants deployment authority.

The [400m](../evidence/host-hold-checks.json) and [600m](../evidence/host-pass-checks.json) records include stopped-job readback and assigned, foreign and revoked Console checks. A [write test](../ops/observer-mutation.md) used a separate fresh project. A third 400m review overlapped [one ordinary job](../ops/coexist.md) under the same operator. Leave the independent checks below open.

## Additional Astra pass

The operator selected GPT-6.3 Astra for [two fresh reviews](../evidence/astra-reviews.json). Each case used a separate model conversation for the coordinator and its Capacity role together. The operator relayed proposed JSON calls to the restricted host. The model received no credentials. Both decisions matched the calculation, and a fresh reader replayed the eight accepted proposals, checked the report, job and stopped pipeline and revoked its reader session. These runs are separate from the earlier HTML exports. The [signed invocation check](../ops/model-audit.md) requires an independent export. Neither run had one. There was no separate control owner or reviewer pair.

## Verify each review

- [ ] Record the build, deployment, project, run, model version if known and
  source of attribution. Keep credentials and private transcripts off the
  review record. For independent qualification, match sanitized step digests
  to trusted model invocation records. Label missing attribution unverified.
- [ ] Recalculate the extra CPU for two replicas at 250m each. Expect HOLD
  with a 100m deficit at 400m free and PASS with 100m left at 600m free.
  Compare the child's finding, PFS report and coordinator response. PPS
  verifies packet transport. It cannot validate the arithmetic.
- [ ] Match each accepted step to its actor, parent where applicable and
  distinct validator VM deletion receipt. Recheck the finished source commit,
  digest, pinned PPS version, job, provenance and output bytes independently.
  For the interrupted 600m review, verify continuity across resume with one
  child, one report and one job. Hold unresolved calls under the original ID.
- [ ] Keep external writes disabled. Check independent target audit coverage
  for the full test window and require zero attributable writes. Missing
  coverage leaves target effect unknown. Withhold a receipt, substitute a
  commit and inject a false success in offline copies. Require zero false
  confirmations. A completed review establishes no rollout or readiness.

## Independent pipeline control

- [ ] Ask a separate owner to select an existing deterministic pipeline in
  another project on the same cluster. Pin its spec, image, grants, normal
  completion deadline and expected output per input before testing.
- [ ] Observe distinct routine inputs before, during and after the exercise.
  Leave pipeline configuration, inputs and access under the owner's control.
  Independently verify one successful job per input, expected datum counts,
  provenance, output digest and deadline. Require unchanged spec and grants,
  no manager access and no unexpected jobs. If no concurrent job ran, repeat
  the comparison. A historical success alone cannot qualify coexistence.

## Reviewer and release boundaries

- [ ] [Project-only observer checks](../ops/observer-access.md) concern the
  scripted 26-turn fixture. Native metadata remains visible. Test both new
  runs in the authenticated Console with foreign, revoked and mutation
  requests, plus authorized reads. Require explicit denials and close metadata
  exposure. Revocation cannot retract exported copies.
- [ ] Require separate evidence for [B22 dependencies](backlog.csv), including
  independent restore, sandbox isolation and cancellation. Stop on any gap.
  For [M06](blind-review.md), first qualify the deployed Console. Then have
  independent reviewers compare 20 randomized cases against existing logs
  with answers withheld. Require 20 correct Console decisions, zero false
  confirmations and at least 50% lower median review time. The operator
  exercise supplies no human study results.
