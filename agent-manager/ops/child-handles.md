# Child report handles

[ChildHandles](../harness/pach_harness/child_handles.py) is the local M03
ledger for a single synthetic run. It controls which verified reports the
manager can resolve. Native project and repository grants still govern
direct PFS and S3 access.

## Admit the tree

Give the ledger an absolute, unused path under a private directory owned by
the trusted host (0700). Store the trusted manifest separately for recovery.
The host supplies a tenant, a `pam-tree-` project with ten lowercase hex
digits, a 32-hex run ID, a shared byte budget and an actor map. Each actor
maps to a distinct robot name and its parent. Nonconsecutive IDs work.
Only `a1` has no parent. The tree permits up to ten actors and three levels
below the root. Never put a session token in this map.

```python
from pach_harness.child_handles import ChildHandles

actors = {"a1": (parent_robot, None),
          "a4": (capacity_robot, "a1"),
          "a6": (recovery_robot, "a1")}
settings = dict(tenant="synthetic", project=project, run_id=run_id,
                actors=actors, budget=65536)
handles = ChildHandles(path, initialize=True, **settings)
```

Use `ChildHandles(path, **settings)` on restart. Initialization exclusively
creates a private SQLite file. Reopening requires exactly the original
scope, robot assignments, parent edges and budget. If a file goes missing
or the ledger no longer matches, stop publication and preserve the remaining
records. Never reset the budget by initializing another ledger for that run.

## Publish and verify once

On every operation the trusted host must verify the current native session
and authorization for the selected actor. Pass a `native_identity.Principal`
whose subject and principal both equal the full authorized robot identity.
The root uses role `manager` and children use `worker`. The actor argument
always names the caller. Keep credentials and caller selection outside the
model. A Principal is an assertion from the host, with no credential
validation or live revocation check inside the ledger.

1. Validate the report and call `reserve(caller, actor, content)`. Each actor
   has one fixed repository named `evidence-<actor>` and one path,
   `/report.md`. The ledger pins the byte length and SHA-256 before any
   upload. Each report is bounded to 16 KiB of public UTF-8 text and the
   run to at most 64 KiB. The host still owns secret review and redaction.
2. Only `new=True` authorizes a first upload. A retry of identical bytes
   returns the same 32-hex handle and `new=False`. Changed bytes conflict.
   A crash or uncertain reply leaves the reservation pending and charged.
   Do not upload again. Reconcile using the separately retained input commit
   and the original reservation, or hold the case if proof is missing.
3. Check the exact project, user repository, finished commit ID, one-file
   manifest, path, size and digest using the native reader. Compare PFS and
   S3 bytes when both are required. Call
   `confirm(caller, actor, handle_id, commit, verified)` with the exact
   readback bytes. Only the owner can confirm. Repeating that same receipt
   is safe. A branch name, substitute commit or altered readback is refused.
4. An owner or ancestor can use `resolve(caller, actor, handle_id)` for a
   verified report. It returns the owner, repository, path, handle ID,
   digest, size, state and pinned commit. Inspect only that immutable
   commit under current native grants. A sibling cannot resolve the
   handle. A pending report cannot be used as a pipeline input.

The host can inspect `usage()` for total pending and verified bytes. SQLite
serializes reservations before returning permission to publish. The file
contains pins and scopes, with no report bodies or credentials. The ledger
cannot detect rollback of an entire volume. On recovery, compare against
independent host receipts and native commits before resuming. To disable
this integration, stop new publications, revoke the temporary robot grants
and retain the private ledger for reconciliation.

## Verify locally

From the harness directory, run the synthetic tests below. These cover
concurrent reservations, restart, idempotency, ancestry, denied callers,
changed readbacks and missing storage. They perform no native operations.

```sh
python3 -B -S -W error -m unittest tests.test_child_handles
```

## Check the two native workspaces

Use only the prepared [dedicated pilot](native-auth.md), the trusted workstation and working IPv4 gRPC and S3 forwards. Confirm deployment, context, namespace and release. Run from the standalone root. The command creates one fresh synthetic project, keeps both finished reports and leaves a private reconciliation directory.

```sh
umask 077
export RUNTIME="$PWD/.runtime"
cd harness
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf '%s\n' "$PROJECT"
python3 -B -S -m pach_harness.child_probe --native --runtime "$RUNTIME" --project "$PROJECT"
```

The [first native run](../evidence/child-handles.json) used four temporary robots. The project writer handled setup. The parent could read both child reports. Each child had write access to its own repository only. The trusted host used these credentials on behalf of the actors. No model or worker received them.

Both children published exactly one file. The manager reopened its ledger between reports, refused a request one byte over the shared limit and accepted the exact 103-byte total. The same handles survived an exact retry. PFS and S3 each returned four valid owner or parent reads, denied both sibling reads and denied four previously valid reads after the grants were removed. All four sessions were then revoked.

The project retains native metadata. The role checks require the installed 2.12.2 permission sets, including the pipeline-reader administration permissions of repoReader. The test makes no assertion about hiding repository names. If any check fails, hold the case. Inspect the private admission, commit checkpoints and bindings in this project. Remove only residual grants and sessions for these test identities. Never repeat a pending write.

## Require the restricted parent role

The trusted operator can add `--file-reader` to either `child_probe` or
`child_pipeline` on a server that supports `repoFileReader`. From `harness`,
with the same private runtime and forwards, use a fresh project for each run.

```sh
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
python3 -B -S -m pach_harness.child_pipeline --native --file-reader --runtime "$RUNTIME" --project "$PROJECT"
```

Before project creation, the probe checks the server's advertised roles for
`REPO_READ`. An unsupported server blocks the run. There is no fallback.
After granting access it verifies the exact role and all six permissions on
each child repository under the parent identity. Those permissions are
`REPO_READ`, `REPO_INSPECT_COMMIT`, `REPO_LIST_COMMIT`, `REPO_LIST_BRANCH`,
`REPO_LIST_FILE` and `REPO_INSPECT_FILE`. Any project or pipeline grants for
the parent fail the check. The children retain `repoWriter` on their own
repositories only. The publisher retains `projectWriter` and owns only the
pipeline repositories when present. The PFS and S3 matrix is unchanged.

With restricted metadata, the parent and children cannot inspect resources
outside their grants. For these negative checks the host verifies each session
and requires the caller's `pachctl auth check project` or `auth check repo`
response to report empty roles and permissions. A failed command or missing
response blocks the run. Positive checks still inspect each granted repository.

The recovery process verifies the role against the pinned admission and
rechecks current grants before reading the original report. Successful
opt-in results include `parent_role` and `parent_permissions`. A blocked
result names the requested role only. Runs without the flag still use
`repoReader`. Earlier evidence covers that default mode only.
