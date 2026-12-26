# One image commit, two jobs

Verified at `e15112ac8e5ad64f6949d94aab01045049e514d7`.

Pachyderm records which versions of data and pipeline specifications produced an
output. PFS (Pachyderm File System) owns versions and their dependency graph.
PPS (Pachyderm Pipeline System) owns pipeline definitions and jobs. Kubernetes
runs the processes that do the work. Start with the repository's OpenCV example.
This is a source walkthrough with hypothetical files. It requires no cluster.

## Predict the work

Assume both pipelines exist and the next input snapshot has just two top-level
files, `bay.jpg` and `hill.jpg`. In this example the nodes below are repository
snapshots and the arrows are input dependencies. Spec and metadata repos are omitted.

```mermaid
flowchart LR
    A["images · 2 files"] -->|"/*"| B["edges · 2 datums"]
    A -->|"root /"| C["montage · 1 datum"]
    B -->|"root /"| C
```

A datum is one logical unit of input for the transform. The [edges spec](../../../../examples/opencv/edges.pipeline.json#L6)
selects each top-level entry. [edges.py](../../../../examples/opencv/edges.py#L9)
reads under `/pfs/images` and writes PNGs under `/pfs/out`. The [montage spec](../../../../examples/opencv/montage.pipeline.json#L6)
takes the Cartesian product of two **root** selections. Each selects one
directory, so the product is one datum containing both trees. Its command writes
`montage.png`. If both globs instead selected the two individual files, there
would be four pairs. Several datums would then target the same output path.

Check [glob expansion](../../../../src/server/worker/datum/worker.go#L115),
[createCross](../../../../src/server/worker/datum/create.go#L155) and
[TestIterators / Cross](../../../../src/server/worker/datum/iterator_test.go#L71).
Datum count, job count and pod count answer different questions. Multiple datums
can be [batched into a single task](../../../../src/server/worker/pipeline/transform/registry.go#L431).

## Follow the commit-set ID

Call the new commit-set ID `C`. For this example the pipelines are ordinary
transforms with automatic propagation and unchanged specs.

1. The client [starts a commit](../../../../src/server/pfs/server/server_commit.go#L139)
   on the images branch. The previous images head becomes its parent. The
   [propagation pass](../../../../src/server/pfs/server/server_branch.go#L43)
   reaches montage through two paths but visits its output branch once. It opens
   downstream commits and pins their direct upstream versions. The edges output's
   parent is the previous edges output. Its inputs include the new images commit
   and the applicable edges spec.
2. In that same metadata transaction, [PPS creates jobs](../../../../src/server/pps/server/api_server.go#L3493)
   for edges and montage. Each uses `C` within its own pipeline. The ID by itself
   identifies a set. Keep the project and pipeline to select one job. The jobs
   can already exist while the images commit is empty and open.
3. Uploading and finishing the input lets [PFS finalize it](pfs.md).
   The [worker leader checks inputs](../../../../src/server/worker/pipeline/transform/registry.go#L512).
   Edges can now run. Montage still needs the edges output to finish. A failed
   required input can make a downstream job unrunnable.
4. Workers return output and metadata filesets. After [job finishing](../../../../src/internal/ppsutil/util.go#L322),
   PFS validates the output commit and the [PPS finish hook](../../../../src/server/pps/server/transaction_defer.go#L136)
   records the corresponding result. Inspect the commit error even when the user
   process exited successfully.
5. On the next commit, change only `hill.jpg`. With a valid base, unchanged salt
   and normal skipping, edges can reuse the successful bay datum. The changed root
   input means montage must recompute. Compare [datum identity and hash](../../../../src/server/worker/common/common.go#L40)
   and the [skip condition](../../../../src/server/worker/pipeline/transform/worker.go#L176).

## Check what the reviewer can see

An operator and a reviewer can see different results for the same commit set.
With restricted metadata enabled, [named pipeline reads](../../../../src/server/pps/server/api_server.go#L2869)
require project visibility or read access to the output repo. Listing jobs for
a [specific pipeline](../../../../src/server/pps/server/api_server.go#L821)
also requires `PIPELINE_LIST_JOB`. In the [isolated role test](../../../../src/server/auth/server/testing/restricted_file_reader_test.go#L336),
an output file reader sees the pipeline and its spec commit but cannot list its
jobs. Check the caller's permissions before interpreting a missing job as a
failure of propagation.

When an expected job set is absent, compare [commit set visibility](../../../../src/server/pfs/server/server_commit_set.go#L78)
with the caller's repository grants. The [restricted job set inventory](../../../../src/server/pps/server/api_server.go#L613)
can omit a set even with a matching project filter. The
[two-project control](../../../../src/server/auth/server/testing/restricted_file_reader_test.go#L772)
shows why an unrelated hidden set must not displace a visible result.

## Test the explanation

- [TestWaitJobSet](../../../../src/server/pachyderm_test.go#L1628) builds four stages.
  The assertions expect 13 commit records and four jobs. Public inspection includes
  system repos and upstream provenance. Counting commits to infer jobs is unreliable.
- [TestSkippedDatums](../../../../src/server/pachyderm_test.go#L5939) adds a file
  and checks that the earlier datum is skipped in the new job.
- [TestValidationFailure](../../../../src/server/pachyderm_test.go#L9868) exercises
  output validation. Read these Minikube tests as examples before considering execution.

For a stall, inspect the last successful transition. Missing job records point
toward [transaction propagation](runtime.md). Existing jobs with finished inputs
lead to [pipeline and worker state](pps.md). An absent worker pod calls for
[deployment checks](deployment.md). A job stuck finishing leads back to [PFS](pfs.md).
