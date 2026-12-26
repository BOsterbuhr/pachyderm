# Verify a native copy pipeline across an upgrade

Use the [prepared authenticated installation](native-auth.md) on the trusted Docker Desktop workstation. Verify the dedicated context, namespace, release, local 2.12.2 binaries and exclusive gRPC forward to `127.0.0.1:30650`. The probe requires the private operator runtime, the pinned BusyBox image and the `desktop-worker` node. Confirm the pilot pause and resume checks support stopped version 2 workers before running this probe.

The [recorded local exercise](../evidence/revision-probe.json) passed. Both explicit packets produced distinct digests. In addition to an empty bootstrap, the upgrade itself created a version 2 job using the previous input. Its output matched version 1. The two job histories remained readable after the version 2 worker reached zero replicas. Only the description changed. This does not test a change in executable code or a migration during a running job.

## Run once

Set `RUNTIME` to the absolute private pilot directory. From the standalone repository root generate a fresh name and let the probe create it. Do not run other workloads or change grants in this project.

```sh
umask 077
cd harness
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf '%s\n' "$PROJECT"
python3 -B -S -m pach_harness.revision_probe --native --runtime "$RUNTIME" --project "$PROJECT"
```

The operator creates one project, records its private `native-tree.json` marker and issues a temporary project writer. The writer creates empty `tasks` and a normal `review-notes` transform that copies `/task.json`. The probe waits for the first job to succeed before updating because the server stops unfinished jobs from the previous version.

A separate robot with only `repoReader` on the two repositories must read the first job and receive a specific `REPO_WRITE` denial on the output repository when submitting the fixed update. A generic error fails this check. The writer checks the dry run and makes one update with the description `Synthetic copy revision 2`. The image, command, input and resource settings stay fixed. A new input must produce a distinct version 2 job.

## Check the result

Require exit zero and `status=verified`. The private `$RUNTIME/$PROJECT/revision-probe.json` contains the two explicit jobs, spec IDs, spec and content digests, and datum counts. The helper rechecks canonical input and output bytes, exact file manifests, job identity, direct parents and the original effective spec through pipeline ancestry. It accounts separately for an optional empty version 1 bootstrap and a version 2 job that copied the old input as a result of changing the spec. No extra jobs qualify.

Cleanup stops only the fresh project's `review-notes` pipeline, checks its paused state, and removes the writer’s direct project and repository grants. A fresh reader rechecks both revisions after stop. Temporary reader bindings and robot sessions are revoked. The synthetic project, commits, stopped pipeline and private input and job receipts remain for audit. This check demonstrates historical integrity for a drained upgrade. A repository reader can see both revisions. It also has pipeline-reader administration permissions on this release. The check grants no authority over a deployment target.

The probe limits workload commands to 180 seconds each within a 12-minute window. Cleanup runs independently. On interruption, nonzero exit or missing final receipt, treat the result as inconclusive. Verify that this exact project’s pipeline is stopped and its temporary robot grants and sessions have been removed. Preserve the partial records and investigate any unexpected jobs or bindings. Never retry an ambiguous submission or update. Use a new name for a later exercise.
