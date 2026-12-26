# Verify a completed host-step case

Run this command from `harness` on the trusted pilot host. Use the private runtime and original project from a completed [host-step review](host-step.md). Check the dedicated Docker Desktop context, namespace, release and [native authentication and loopback forwards](native-auth.md) first. The OpenShell gateway can stay off. Leave the review pipeline stopped.

```sh
umask 077
: "${RUNTIME:?Set RUNTIME to the existing absolute private directory}"
: "${PROJECT:?Set PROJECT to the completed pam-tree project}"
python3 -B -S -m pach_harness.host_readback --runtime "$RUNTIME" --project "$PROJECT"
```

The name must be `pam-tree-` followed by ten lowercase hex digits. Run separately for each quota case. Keep the private directory intact. A fresh process takes a shared lock and reads the closed SQLite databases without creating or migrating state. It checks the original host and deployment pins, validator digest, completed snapshot, checkpoint history, call records and exact set of upload bindings before opening a native session.

The operator creates one temporary robot and grants `repoReader` on `tasks`, `review-notes` and the evidence repositories in the verified inventory. Cleanup removes the grants, revokes the session and checks revocation. Those identity operations are the only server changes. The observer restricts Pachyderm operations to version checks, inspection, waiting on existing IDs and file reads. Keep the credentials on the host. The native reader role also includes pipeline-reader administration.

## Interpret the result

Exit code 0 and `status=verified` mean every recorded report has one matching job and output, with at least one complete chain. The returned report and job counts reflect this case. Check the project, specification commit and pipeline version against the original case. An actor can submit only its own authorized report. A read can refer to its own or a descendant's visible evidence. The command checks these permissions against the checkpoint history.

For each report, the reader verifies the exact bytes and digest, the input packet derived from those bytes, the successful job and its one processed datum, and the output bytes and direct provenance. It checks project, repository, commit and path, the pinned transform and effective specification, version 1 and paused pipeline state. Verification uses the recorded IDs even when a branch has advanced.

The `job_times` array lists one entry per verified job in case order. Each entry contains `job`, `job_started_utc` and `job_finished_utc` from the same native PPS response used to validate the job. The original UTC strings retain up to nine fractional digits. Missing, invalid or non-UTC times and a finish at or before the start put the case on hold.

For the [ordinary pipeline comparison](coexist.md), match the control's during sample to a verified review job on the same deployment. Compare the timestamp values in UTC, preserving fractional precision. The later start must precede the earlier finish to establish overlap. Readback alone does not establish overlap.

Exit code 1 and `status=hold` mean verification or cleanup was unconfirmed. Check for an active writer, missing records, changed deployment or pipeline, missing or foreign output, or an outstanding reader grant. Preserve the original case and investigate. Do not rerun the job or recreate missing files to clear a hold.

The result covers recorded lineage on this deployment. It relies on the original private records and does not establish independent custody, the accuracy of the quota decision or an external deployment effect. The command always leaves the target effect unknown.
