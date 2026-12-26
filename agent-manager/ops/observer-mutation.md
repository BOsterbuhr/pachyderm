# Probe native writes as a project viewer and an unassigned peer

This opt-in operator check **creates and retains one synthetic project** on the prepared Pachyderm 2.12.2 Docker Desktop pilot. It attempts real writes with both private synthetic user sessions. Reserve this check for the trusted workstation. Keep the operator configuration and credentials away from agents, browsers and workers.

## Run once on a fresh project

Follow [the native authentication guide](native-auth.md) to check the dedicated context, namespace and release, start the trusted `forward-auth` process and verify the reviewer and peer sessions. Keep the plaintext gRPC and S3 forwards on `127.0.0.1` ports 30650 and 30600 under exclusive control. Use an absolute `RUNTIME` path to the prepared private directory. Allow no concurrent changes to the project, grants, forwards or profiles.

From the Agent Manager root, generate a new project name locally. Let the command create it. Keep the name for the audit, including on a failed attempt.

```sh
umask 077
cd harness
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf '%s\n' "$PROJECT"
python3 -B -S -m pach_harness.observer_mutation --probe-writes \
  --runtime "$RUNTIME" --project "$PROJECT"
```

The helper accepts only `pam-tree-` followed by ten lowercase hexadecimal digits. It refuses an existing local case or server project. It reserves its own directory and requires a successful native project creation before touching anything inside the project. There are no selectable user names, repository names, paths, payloads or endpoints. The historical review trees and receipt projects stay untouched.

## What a verified legacy result establishes

1. The operator creates the empty `data` repository. Both users start without project or repository permissions. A fresh 15-minute robot gets `repoWriter` on this repository only. It writes `/sentinel.txt` using PFS, then replaces it with different bytes using S3. The check requires anonymous S3 rejection, two distinct finished PFS commits with matching contents and a successful pinned S3 read. It removes the writer binding and revokes the robot before the user attempts.
2. Only the reviewer receives `projectViewer`. The check compares direct bindings, native permission lists and inspection results. The reviewer has only `PROJECT_LIST_REPO` on the project. The peer has no project permissions. Both have zero repository permissions.
3. Each user attempts to create `canary`, put a constant canary at `data@master:/canary.txt` and PUT that same key through S3. Success requires the exact native denial naming that user and the project for `PROJECT_CREATE_REPO` or the repository for `REPO_WRITE`. The gateway error must also identify the exact request path. Generic HTTP 403 or 500 responses, missing objects and timeouts cannot pass.
4. The helper removes the temporary viewer binding, verifies the original grants and checks that the repository list, master commit, one-file manifest and sentinel bytes still match. It rechecks the operator and both user sessions. A zero exit and `status=verified` indicate all six denials passed. The private result is saved once at `$RUNTIME/$PROJECT/observer-mutation.json`.

## Restricted fork mode

This is a separate opt-in test for a **qualified disposable fork installation**. Use the [matching prerelease client](baseline.md#matching-operator-client), the clean server revision `23ebd2e584d49fcefac989a76971d35ec025db9b` with version `2.12.2-pam.23ebd2e584d4`, restricted metadata and native authentication. Do not use the [image smoke archive](baseline.md#release-limits) for a live trial. The stock pilot rejected the read-only version check. No strict write trial ran on that cluster. Keep the stock runtime untouched. These instructions assume a separately prepared fork runtime, two existing user sessions, their control receipts and the synthetic six-agent review. The release bootstrap remains pinned to the original release.

The ordinary CLI looks up repository metadata before uploading a file. An unassigned peer can fail that lookup even if a write was never attempted. The [one-shot client](observer-put/main.go) invokes the public PFS write method directly and accepts only the expected writer success or exact subject, repository and `REPO_WRITE` denial. It verifies the fixed loopback endpoint, deployment identity, cluster state, session principal and expiry using a temporary private configuration. It never accepts a user-specified file path or body.

### Build and test the native client

First build the two [matching CLI copies](baseline.md#matching-operator-client) on an ARM64 Mac. Keep the absolute path to the build directory in `build`. The [CLI regression test](observer-put/cli_test.go) checks the first copy's digest and uses a synthetic loopback server to exercise the client error messages. This test covers CLI formatting. The [native handler tests](isolated-auth.md) separately check authorization decisions.

Use Go 1.24.2 on the trusted workstation, starting from the standalone Agent Manager root. Use a fresh local fork checkout with the pinned SDK and a prefilled module cache. A clean worktree at the specified revision suffices. Build for the workstation, with no Linux cross-compilation settings inherited from the server build. Keep `RUNTIME` private and its `bin` directory owner-controlled.

```sh
set -eu
umask 077
helper="$PWD/ops/observer-put"
fork=$(cd ../pachyderm && pwd)
scratch=$(mktemp -d)
rev=23ebd2e584d49fcefac989a76971d35ec025db9b
git -C "$fork" worktree add --detach "$scratch/src" "$rev"
(
  cd "$scratch/src"
  unset GOOS GOARCH GOARM64 CGO_ENABLED
  export GOPROXY=off GOTOOLCHAIN=local
  PAM_OBSERVER_PACHCTL="$build/first-pam-pachctl" \
    go test -mod=readonly -trimpath -count=1 -timeout=75s \
    "$helper/main.go" "$helper/main_test.go" "$helper/cli_test.go"
  go build -mod=readonly -trimpath -o "$scratch/pam-observer-put" "$helper/main.go"
)
git -C "$fork" worktree remove "$scratch/src"
python3 -I -B -S - "$scratch/pam-observer-put" "$RUNTIME/bin/pam-observer-put" <<'PY'
import os, shutil, sys
with open(sys.argv[1], "rb") as src, open(sys.argv[2], "xb") as dst:
    shutil.copyfileobj(src, dst)
    dst.flush()
    os.fchmod(dst.fileno(), 0o500)
PY
```

### Run the restricted trial

Apply the same operational prerequisites as above. Verify both signed control receipts and the six-agent review fixture with the [schema 3 read check](observer-access.md#qualify-generic-s3-object-denials). From the standalone root, run the following only on the designated environment with permission to create the retained synthetic project and temporary bindings.

```sh
cd harness
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf '%s\n' "$PROJECT"
python3 -B -S -W error -m pach_harness.observer_mutation --probe-writes \
  --require-hidden-metadata --require-sanitized-s3 --runtime "$RUNTIME" --project "$PROJECT"
```

Both flags are required together. The command repeats the read checks before creating anything. The writer must receive an empty successful S3 PUT response whose version matches the new PFS commit. It then checks the new project and repository against the operator's inventory, requires visibility for the viewer and explicit denials and catalog omission for unassigned users. The same signed user session must read its own pinned control before and after each batch of attempts. Anonymous control reads must fail.

Schema 2 reports the native denial separately from the generic S3 `403 AccessDenied`. An anonymous request can receive the same status. The response must have the exact resource and expected XML fields without a version header. A different identity, permission, version or response shape blocks the test. The [isolated handler results](isolated-auth.md) and in-memory SDK tests cover these operations separately. They do not establish a live result with Dex. The check concerns the visible PFS branch and file state. It cannot exclude temporary storage allocations.

## Handle a blocked or interrupted run

Treat a nonzero exit or missing success report as inconclusive. Leave the project and its contents intact for inspection. The helper attempts cleanup even on lost grant responses. A process loss or unavailable cluster can interrupt cleanup. Verify direct bindings under the trusted operator account on this exact fresh project and its `data` repository. Expect only the root project owner and root repository owner. If a temporary reviewer or writer grant remains, remove that specific binding and verify the robot session is revoked or expired. Investigate any unexpected repository, commit, file or grant. Keep raw diagnostics and profiles private. Use a new name for each later attempt.

The probe samples three operations at one point in time. Metadata may remain visible. It makes no claims about other roles, cluster privileges, deletion, binding changes, issuer validation or dispatch authorization.

## Local result

The [standard CLI result](../evidence/observer-mutation.json) records six explicit write denials and a verified, unchanged sentinel on 2.12.2. A separate diagnostic run with the same checks passed in another project. The first two preparations stopped at the create-repository check because the client wrapped the denial in a gRPC PermissionDenied message. The operator verified that both retained only the original repository, sentinel and owner grants. These two attempts are excluded from the result.

This covers a fresh project with no repository grants to either user. The read-only Console should continue to withhold native credentials. Do not generalize these denials to the broader repoReader role or to the visibility of project metadata.
