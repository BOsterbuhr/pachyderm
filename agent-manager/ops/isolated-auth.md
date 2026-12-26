# Verify the restricted reader in isolation

The [recorded run](../evidence/isolated-auth.json) exercised four synthetic Go integration tests from [the pinned fork](https://github.com/BOsterbuhr/pachyderm/commit/23ebd2e584d49fcefac989a76971d35ec025db9b). All four passed and their disposable containers were removed. These are tests of the fork's handlers. The installed 2.12.2 server still discloses project metadata and does not advertise `repoFileReader`. The [live observer check](observer-access.md) remains necessary.

## What ran

The repository's `realenv` test server connects the auth interceptor, native auth, PFS, storage workers and PPS handlers with local storage, a test Kubernetes client, temporary etcd and a fresh PostgreSQL database. It sets `PFSRestrictMetadata` before constructing the PFS server. Native test activation creates an in-memory root credential and short-lived robot sessions. No test calls an enterprise activation endpoint or uses the pilot's license, Dex account, Kubernetes configuration or database.

| Test | Positive control | Other assertions |
| --- | --- | --- |
| `TestRestrictedFileReader` | Read the pinned bytes with the six repository permissions. Check direct and inherited grants, restore viewer access and read again. | Reject hidden and unknown projects through V2, omit inaccessible names from lists, deny reads by viewers and peers, reject commit creation and reader ACL changes. Remove membership or a direct grant without changing sessions. Revoke a session with the role still bound. |
| `TestRestrictedS3FileReader` | Run the native S3 router on loopback. List the one authorized bucket and read two pinned versions after the head moves. A fresh session still works after its predecessor is revoked. | Reject anonymous and revoked credentials, hide the sibling bucket and forbid reads of its contents. After withdrawing the grant, listing is empty and the same token loses read access. |
| `TestMetadataFlagOff` | With native auth active and restrictions disabled, an unassigned user retains the implicit spec read granted by PPS. | Verify the exact branch head, branch list, commit set, set list and file bytes on a separate synthetic spec fixture. |
| `TestRestrictedCommitSetWait` | A reader with two repository grants receives a finished row and can read the pending member directly after it finishes. | Remove the first grant before finishing the second member. The open stream denies the next row. A new request returns both members after restoring the grant. |

### Pipeline and spec visibility

The synthetic pipeline test checks named inspection with and without details, ancestry and named history against the same project or output-repository access as discovery. A viewer and either output reader see the expected pipeline. An input-only reader cannot inspect the pipeline. Hidden and unknown names receive the same denial. The file-only role cannot list named jobs. The full repository reader sees the job reference and output commit. Neither output role alone reads the input bytes.

The test also checks direct spec inspection by branch and by pinned ID, a bounded list and a subscription. A second subscription stays open while the output role is removed. An authorized owner then updates the synthetic pipeline. The existing stream returns a permission denial on the next delivery and sends no second revision. Idle subscriptions can remain open. A viewer can still read the first version by commit set after the update. That response omits the pipeline credential. The observer who lost access is denied. The test environment creates pipeline and job records without executing a worker.

### Public branches and files

In restricted mode, branch inspection checks repository visibility before lookup and again before sending the result. A spec branch uses its output repository for this decision. A filtered spec listing also requires the existing branch list permission. The server rechecks visibility before sending each result. Lists use pages of up to 100 branches. Concurrent additions or deletions can move rows across page boundaries. Quiesce changes before collecting an inventory for comparison.

Public file reads check spec visibility before resolving the commit. This covers file inspection, download, tar, listing, walk, glob, both sides of a diff and acquisition of a file set. Ordinary file permissions still apply. A PPS update produces an empty marker. The tests distinguish a permitted empty result from an explicit denial. They also reject inconsistent references and invalid repository components.

### Commit sets and role changes

Restricted public requests require visibility and commit access for every repository represented by a set, including related commit references. Inspect requires `REPO_INSPECT_COMMIT`. Listing requires `REPO_LIST_COMMIT`. A project viewer can see a pipeline while lacking access to a set containing ordinary data commits. A set with incomplete access is omitted from inventory. A direct request receives the same generic denial for hidden or unknown sets. The handler rechecks the whole set after a wait or a previous delivery. This increases the work per row for large sets. The test does not measure production latency.

The two-project PPS control creates a newer job in a hidden project. With restricted metadata enabled, the observer cannot inspect that job set. Both global and project-filtered job set lists with a limit of one return the visible item. The hidden set does not consume the limit. The inventory skips only the specific hidden-set denial. This test covers non-waiting, no-detail job sets. It does not establish behavior for expanded jobs, job details or a wait by job set ID.

### Object writes and revocation

The object handler returns a generic HTTP 403 `AccessDenied` for native GET, PUT and DELETE permission failures. A denied PUT and DELETE on the mutable branch each leave the PFS head and bytes unchanged. A separate writer updates and deletes the same object. The test verifies new commit IDs and replacement content, an empty deletion commit, an authorized 404 for the missing key and successful historical reads. An invalidated session still receives `InvalidAccessKeyId`.

The [signed read probe](observer-access.md#qualify-generic-s3-object-denials) has a separate mode for this response format. The [restricted write probe](observer-mutation.md#restricted-fork-mode) requires the pinned fork and an exact PFS write denial alongside the signed response.

In the isolated test, a synthetic project viewer and an unassigned peer each used a distinct private receipt in a second project. The same session proved its identity and read that receipt before and after the denied native and S3 writes. Anonymous receipt reads were rejected. Both identities received exact native denials for creating a repository and writing a file. The signed object PUT returned a redacted 403. The repository list, target commit and contents stayed unchanged. A separate authorized writer received an empty success response with the new commit ID as its version. These tests used disposable robot identities, a loopback router and fresh databases.

## Repeat locally

Run from the standalone Agent Manager directory on a trusted Docker Desktop ARM64 host. Use Python 3.11+, Go 1.24.2 and the `desktop-linux` context. The verifier requires the [pinned PostgreSQL image](../evidence/isolated-auth.json) in that daemon's cache and refuses to pull images. The Go compilation runs on the host and can fetch modules allowed by the Go configuration. For a fully offline repeat, prefill the module cache and set `GOPROXY=off`.

```sh
set -eu
umask 077
fork=$(cd ../pachyderm && pwd)
scratch=$(mktemp -d)
git -C "$fork" worktree add --detach "$scratch/source" 23ebd2e584d49fcefac989a76971d35ec025db9b
python3 -I -B -S ops/isolated-auth.py --checkout "$scratch/source"
git -C "$fork" worktree remove "$scratch/source"
```

Use clean, reviewed source. The binary digest identifies the suite used in one run. Compiler settings and revision metadata can change that digest. The verifier compiles only the auth test package. It runs each named test in a separate non-root container with loopback networking only, an ephemeral writable directory and no host mounts. A new random identifier separates the databases on every invocation. The Go helper checks active interfaces and database names before any migrations. Running the Go test without the runner skips it. A skip cannot generate successful evidence.

On failure the wrapper emits a bounded error. It checks the container ID and random label before removing any residual container. If interrupted, inspect only matching resources with `docker --context desktop-linux ps -a --filter label=pam.native-auth` and confirm ownership before cleanup. Do not retain raw test logs or pass a development or pilot database to the test.

## Remaining checks

The role grants access to the repository's history. The host still needs separate workspaces and pinned handles for path and commit scope. The tests cover the specific public operations and records above. Branch graph traversal, raw file set capabilities, multipart and copy operations, long transfers, large inventories and broader flag-off compatibility still require qualification. Before deployment, verify the separately versioned fork image against the operator client, live identity-provider mapping, spec and pipeline visibility, gateway writes, rotation and recovery. A successful simulation of the handlers cannot authorize a cluster upgrade, staging or production.
