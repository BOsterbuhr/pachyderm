# B22 · Ordinary pipeline control

Run this comparison only on the dedicated synthetic pilot. A single operator starts a fresh, ordinary Pachyderm copy pipeline alongside a separate [host review](host-step.md). The copy process uses no model, VM, dispatch service, agent tool or external destination. Each process needs its own project. This test cannot establish independent ownership or prove that the manager lacks administrative access.

## Run from a second terminal

Complete the [native checks](native-auth.md) first. Verify the Docker Desktop context, namespace, release, private runtime and authenticated pachd forward on `127.0.0.1:30650`. Check capacity for another worker. Leave the review stopped until the first sample completes. In `harness`, set `RUNTIME` to the absolute, resolved private directory owned by the operator with mode 700.

```sh
umask 077
: "${RUNTIME:?Set the absolute private directory}"
CONTROL="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf 'Keep control ID %s\n' "$CONTROL"
python3 -B -S -u -m pach_harness.coexist --native --runtime "$RUNTIME" --project "$CONTROL"
```

1. Wait for the JSON line with `phase=before`. This creates a fresh control project, `tasks` and the `review-notes` transform using the pinned BusyBox image. The transform copies `/pfs/tasks/task.json` to `/pfs/out/task.json`. Keep the project ID.
2. Start the separate review. At the review's PPS operation, enter exactly `during` and press Return in the control terminal. Retain the second receipt. A review waiting for input may have no active PPS job.
3. After the review finishes, enter exactly `after` and press Return. Wait for the third receipt and **final summary**. The process accepts no arbitrary packet, command, endpoint or project change. Do not feed both lines up front.
4. Check the exit status, `samples_verified`, three unique jobs, `session_revoked=true` and `decision=HOLD`. Verify the pipeline is stopped and the worker has settled at zero before using the pilot pause helper. Preserve both timelines and record any extra work.

The temporary writer has a 15-minute TTL. Complete the control within 12 minutes, including input waits. Each sample must complete publication and verified readback in 180 seconds measured on the host's monotonic clock. This threshold applies only to the local exercise. A missed deadline fails the comparison. A blocked CLI call and cleanup can extend wall time beyond the deadline.

## Interpret the observations

Each deterministic input has `schema=1`, the control project and its distinct phase. The host checks version 1, spec commit, image, report digest, byte-for-byte copy, finished input and output, direct provenance and a single successfully processed datum. It samples direct project and repo grants before and after each job. Only the expected owner, temporary writer and pipeline bindings are permitted. A digest records those bindings without printing subjects. Native cleanup intentionally removes the writer grants after sampling.

The project job list must contain exactly the submitted jobs so far. One successful zero-datum job at the creation spec commit is allowed and reported separately. The list is scoped to jobs visible to the control identity. Grant and job observations are samples. They cannot detect every transient change.

Compare the control's `job_started_utc` and `job_finished_utc` with the other project's actual PPS job timestamps from the **same deployment**. Require the later start to precede the earlier finish. Missing timestamps or a non-overlapping pair leave concurrency unverified. The CLI never certifies overlap, model attribution, independent ownership or release readiness. Follow the [operator checklist](../planning/model-review.md) for those gates.

## Stop safely

EOF or an invalid line ends the comparison with a nonzero exit. The native session attempts to stop the control pipeline, remove creator grants, revoke its short-lived robot and check revocation. A missing summary, hard interruption or cleanup error leaves status unverified. Inspect the original project and bindings with the trusted operator before any further run. Never repeat an ambiguous write or substitute another job.

The private directory `$RUNTIME/$CONTROL` contains the canonical `native-tree.json` marker used by the pause helper, a `PHASE-input.json` binding written before each upload and, after successful session cleanup, `coexist.json`. The original project and commits remain for inspection. Keep private files and operator credentials out of source control. Never run the agent-tree resume command on this project.

For offline checks from `harness`, run `python3 -B -S -W error -m unittest discover -s tests -p test_coexist.py`.

## Paired observation

The [paired record](../evidence/coexistence.json) joins three copy receipts to a separate eight-turn 400m review. After both pipelines stopped, the operator re-read the two job histories on the same deployment. The record keeps the original nanosecond timestamps from those histories. The middle job interval overlapped the review job by 1.266721667 seconds. All three copy jobs preserved the revision and observed grants, each processed one datum and returned exactly its own bytes.

The control alone reports `overlap_verified=false` because it never reads the review project. The paired check in `harness/tests/test_coexistence_evidence.py` recomputes overlap from the two independent job intervals. These intervals include scheduling time. They do not establish simultaneous CPU execution. Both projects shared an operator. Independent ownership and release readiness remain open.
