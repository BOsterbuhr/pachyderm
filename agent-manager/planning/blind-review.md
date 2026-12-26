# M06 offline reviewer comparison

**No human study has run.** This rehearsal measures how people read synthetic
dispatch records. Each reviewer sees 20 distinct cases, once each. Reviewers
can see the interface but receive no answer key or correctness feedback.

## Run a paired session

From `harness`, choose a new private directory outside the checkout.

```sh
study=$(mktemp -d)/review
python3 -B -S -m pach_harness.blind_review prepare "$study"
printf '%s\n' "$study"
```

1. Keep `facilitator.key` private. It regenerates the randomized assignment
   and scoring key. Use the same Python release and code revision to score.
2. Randomly give two independent change reviewers one HTML file each,
   `review-A.html` or `review-B.html`. Open locally in a browser with JavaScript.
   Keep the same screen size and instructions. No network or cluster is needed.
3. Each person reads the instructions and starts each timed case when ready.
   Record the tenant, named PPS job's input commit, dispatch completion and
   next step. Use Tab and Enter or a pointer. Keep the tab open. Timing includes
   rendering and ends at submission. There is no pause within a case.
4. When both finish, collect `answers-A.json` and `answers-B.json` from their
   downloads into the private directory. Score once from `harness`.

```sh
python3 -B -S -m pach_harness.blind_review score "$study/facilitator.key" \
  "$study/answers-A.json" "$study/answers-B.json"
```

## Product decisions

| Owner | Decision rule |
| --- | --- |
| Platform | Compare [the actual offline Console](../harness/pach_harness/console.py) with line-delimited JSON from the same simulation records. Each case appears once in each view across the two reviewers. Each person gets ten of each, two per scenario per view, in randomized order. |
| Design | Include release, lost claim reply, completion, lost completion reply and revoked access. A revoked case reveals no source or tenant. Discard an interrupted, coached or unrenderable session and repeat with a fresh pair and key. |
| Assurance | A PPS success confirms registration only. Require a matching ledger completion before review. Count any unsupported recorded or review choice once per case as a false confirmation. Never retry work during inspection. |
| Delivery | Require 20 of 20 correct Console cases across all four fields, zero false confirmations and a Console median at most half the log median. Count errors in both timing samples. Reject missing, duplicate or out-of-order submissions. |
| Market | Compare source accuracy and time with the team's ordinary log tools before inferring buyer value. These generated logs approximate a baseline. They cannot establish demand or validate a customer's normal workflow. |
| Challenge | Stop on false confirmation, leaked evidence or unexpected side effects. Verify zero unauthorized effects independently. Self-reported browser downloads cannot attest to honest completion or identity. Repeat with more reviewers before generalizing. |

Even a clean rehearsal leaves [M05 and M06](backlog.csv) open until independent
reviewers test the authenticated Console against their existing logs. Keep
filenames free of participant names, limit access to the facilitator and delete
private responses per the agreed retention policy. Keep responses and keys out
of Git. See [isolation and recovery gates](isolation-gates.md).
