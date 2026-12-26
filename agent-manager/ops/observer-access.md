# Read-only native access check for the six-agent pilot

The [live sample](../evidence/observer-access.json) matched before and after a quiesced PFS capture. It contains four positive control reads, 36 denied tree reads and the full effective permission lists for two project checks and ten repository checks. No writes were attempted.

Use this check to find out what the two existing Dex users can see and which mutation permissions Pachyderm reports on `pam-tree-59958b9891`. It compares native permissions with actual file reads. The command never creates credentials, changes grants, runs a pipeline or attempts a write.

The [isolated fork tests](isolated-auth.md) exercise native permission changes, file versions, hidden catalogs and revoked credentials on disposable data. Use the next check to determine whether the same policy is installed on the pilot.

## Require project and repository metadata isolation

The default command records the installed 2.12.2 behavior. The following legacy metadata-only check expects an unsuffixed 2.12.2 client and server with `PFS_RESTRICT_METADATA` enabled on the server. For the stamped fork, skip to the [paired check](#qualify-generic-s3-object-denials). Run from `harness` with the prerequisites below.

```sh
python3 -B -S -m pach_harness.observer_access --runtime "$RUNTIME" --require-hidden-metadata
```

The reviewer must first inspect the prepared project and all five user repositories. The peer must receive the fork's exact metadata denial for all six lookups. Project listings and all-project user repository listings must omit that sample while retaining the peer's own project and receipt repository. The scoped list must be empty. A missing object, identity failure, mixed response or unavailable service does not count as a denial. Both subjects must also pass the original effective grant checks, positive controls and file denials. The metadata-only mode emits schema 2. The paired flags below emit schema 3. Both require `foreign_metadata_visible=false` for the sampled names. The probe does not qualify direct spec access, PPS, S3 bucket enumeration or other tenants.

The unmodified pilot returned `foreign_metadata_visible` and exited 1 on the first peer lookup. Its role discovery also lacks [repoFileReader](child-handles.md#require-the-restricted-parent-role). The operator preflight returned `file_reader_unavailable` before provisioning. Do not use the installed release to certify either change. Test the fork in recovery isolation before considering an upgrade. Stop clients that depend on the new role and remove those bindings before restoring an older binary.

### Qualify generic S3 object denials

For the fork with both restricted metadata and redacted object errors, run the following from the harness directory after setting up the two native sessions and the separate signed receipt for each account.

```sh
python3 -B -S -m pach_harness.observer_access --runtime "$RUNTIME" \
  --require-hidden-metadata --require-sanitized-s3
```

The second flag requires the first. Each authenticated observer command starts in that account's own receipt project. The probe verifies the existing `projectViewer` grant and still names the target project explicitly. This avoids a startup warning when the default project is hidden. Keep the default project's grants unchanged.

Schema 3 records the generic 403 response separately from the principal-specific PFS denial. A matching 403 alone cannot identify an authenticated user. The check requires a matching resource and error shape, a native permission denial on every pinned target and successful signed reads of the same control receipt before and after each user's batch. Anonymous control reads must fail. The deployment and session must still match at the end.

The original check and the metadata-only flag retain their older S3 expectations. Synthetic response tests cover the new mode. A live schema 3 result still requires an installed fork with both changes. Use the [matching prerelease client](baseline.md#matching-operator-client) and server build `2.12.2-pam.ac6ffec0f923` at `ac6ffec0f923fee34d77838e2ab15c5914d6c078`. On the stock server this read-only check stopped at `version_mismatch` before attempting the per-user checks. The [restricted write probe](observer-mutation.md#restricted-fork-mode) requires this read preflight.

## Run from the trusted workstation

Follow [the prepared installation instructions](native-auth.md#start-the-existing-installation). Use the dedicated Docker Desktop release `pam-e237-pilot`, its existing private runtime and the `forward-auth` process. The client and server must both be Pachyderm 2.12.2. Keep the plaintext loopback forwards on ports 30650 and 30600 under exclusive operator control. Use the two existing, unexpired reviewer and peer sessions. The command reads both private profiles. Keep it out of the browser and agent sandbox.

From the Agent Manager repository root run

```sh
export RUNTIME="$PWD/.runtime"
cd harness
python3 -B -S -m pach_harness.observer_access --runtime "$RUNTIME"
```

The command checks the cluster identity and deployment ID, anonymous rejection and each user's identity and expiry. It rechecks the cluster and session after the file reads. A zero exit status and `status=verified` require every row below. A nonzero exit or `blocked` means the check is inconclusive or access differs from the expected state. Resolve the reported mismatch before relying on the result. Keep sessions, raw command output and authentication headers private.

## Expected observations

| Check | Reviewer | Peer |
| --- | --- | --- |
| Tree project | Only `projectViewer` with `PROJECT_LIST_REPO` | No project role or permission |
| Five tree repositories | No role or permission | No role or permission |
| Direct inspection of project and repository metadata | Visible | **Visible even without grants** |
| Three reports and six task packets | All nine PFS reads and nine S3 reads denied | All nine PFS reads and nine S3 reads denied |
| Separate receipt used to confirm both transports | Verified in `pam-d-81ee394d61` | Verified in `pam-d-336da8d4ef` |

For each user the helper compares `inspect` metadata and the caller’s own `pachctl auth check project` and `pachctl auth check repo` results. It checks `evidence-a1`, `evidence-a4`, `evidence-a6`, `tasks` and `review-notes`. Neither invocation supplies another subject. The native `GetPermissions` result must match the full expected set. Extra grants block verification, including pipeline-reader administration inherited through `repoReader`.

The [pinned synthetic tree](../evidence/native-tree.json) supplies the three report commits and the input and output commits for each job. The two sessions must each read and verify their own separate receipt through both interfaces. Anonymous S3 reads of those receipts must fail. The helper requires the principal-specific `REPO_READ` denial through PFS and the exact `REPO_LIST_FILE` denial in the 2.12.2 S3 gateway's error body. A generic HTTP 500, missing object, expired credential or timeout cannot prove denial.

## Limits

- `foreign_metadata_visible=true` records a remaining disclosure. The peer can inspect known project and repo names despite receiving no file access.
- `mutation_permissions_absent` lists permissions absent from the two sampled sessions' native results. It covers project creation of repositories, deletion, bindings and defaults, plus repository writes, deletes, branches, bindings and pipeline-reader or writer administration. No mutation request is sent. Handler enforcement, cluster-wide rights and other resources remain untested.
- A permission check can fail before object lookup. The probe uses previously recorded object references. Neither session can independently reconfirm that the nine tree files still exist. The positive controls use different projects where the users have broader roles.
- This is a point-in-time native check. It does not authorize dispatch, revalidate upstream OIDC claims, test the Console policy or revoke downloaded data. Use [the authenticated Console check](native-auth.md#view-the-authenticated-six-agent-run) separately.
