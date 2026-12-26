# Bind one evidence handle to a review job

This host-only interface runs on the prepared authenticated synthetic pilot. The
operator provisions one fresh `pam-tree-<10hex>` project with a dedicated writer
and the pinned BusyBox `review-notes` v1 transform. Its input is `tasks@master`.
Keep a single authorized manager writer for this project. Reserve one fixed,
private path per admitted job under an operator-owned 0700 directory outside Git.
Never let a model choose the path, credential, scope, resolver or creation flag.

The parent resolver takes one opaque handle ID. On every invocation it must
authorize `a1` against the original child ledger, then use the current parent
principal to read the finished `evidence-<owner>@<commit>:/report.md`. Return
`(row, bytes)` with the verified ledger receipt extended by the trusted
`tenant="synthetic"`, `project`, `run_id` (32 lowercase hex digits) and `actor="a1"`.
Keep report bytes out of the row. The host checks the receipt, size and digest.
The task contains only scoped metadata and counts. PPS copies that packet.

```python
from pach_harness.handle_job import run

# First admission only, using an already provisioned LivePach writer.
receipt = run(path, client=writer, resolve=resolve, handle_id=handle, create=True)

# Recovery in a new process with the same credential, image and node settings.
receipt = run(path, client=fresh_client, resolve=resolve, handle_id=handle)
```

Creation checks the provisioned pipeline before opening the 0600 binding
exclusively. If this preflight returns `pipeline_unavailable` and the original
path is still absent, restore access and retry the same first admission with
`create=True`. Once a binding exists, use recovery only. The writer rechecks
the revision under the local file lock immediately before publication.
The host records intent before starting the input commit. Branch propagation
can create a job at that point, before the task is ready. The host syncs the
commit ID and packet digest before uploading. Recovery uses these IDs only.
It never starts or finishes a commit, provisions a pipeline or restarts workers.
It rechecks the effective spec, project, writer, deployment, input, successful
job, single processed datum, spec and task provenance, output bytes and digest.
It accepts a stopped pipeline for readback. A lost reply can leave the final
receipt absent. Recovery appends it only after full verification and compares
an existing receipt on every retry.

Treat every `HandleJobError` as a hold. For `publication_unknown`, retry
readback against the original binding. Without a recorded input ID the operator
must reconcile manually. For `missing_or_mismatched_result`, preserve the job
and investigate its pinned commits. Never remove, truncate or replace the file
to retry. This local lock cannot prevent rollback, file loss or a second
independent manager using a different path. The operator owns cleanup, including
stopping the dedicated pipeline and revoking temporary roles and robot sessions.
Retain the project and private records for audit.

From `harness`, run `python3 -B -S -W error -m unittest tests.test_handle_job tests.test_live_pach`.
The offline tests use a simulated cluster and restart a Python process.

## Reproduce the native handoff

Follow the [child workspace prerequisites](child-handles.md#check-the-two-native-workspaces). Use only the dedicated pilot, an unused project and the pinned BusyBox transform. From the standalone root run

```sh
umask 077
export RUNTIME="$PWD/.runtime"
cd harness
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf '%s\n' "$PROJECT"
python3 -B -S -W error -m pach_harness.child_pipeline --native --runtime "$RUNTIME" --project "$PROJECT"
```

The [native result](../evidence/child-pipeline.json) used two child reports. The parent resolved the capacity report. The host discarded the successful publication response before the caller received the input ID. A separate Python process loaded the saved admission against a digest from the trusted launcher. It reopened the ledger, reauthorized the read and recovered the single original job. The new process used the same temporary parent and publisher sessions over local IPC. Neither the administrator credential nor report bodies were sent to that process.

The other authorized handle was refused as a substitute. A fault injected into the client returned an empty body on output readback without changing the native file. That failed verification, and an unmodified fresh read succeeded without changing the saved receipt. PPS recorded one processed packet and an empty bootstrap. The pipeline stopped at zero replicas, all four temporary sessions were revoked and the records remain available for audit.

This is a local process handoff with a fixed synthetic tree. It does not test loss of the launcher, the local disk, the publisher identity or the cluster. Never issue a new publication to recover a missing receipt. If cleanup is interrupted, inspect only this project's worker and grants before closing the exercise.
