# Check native authentication on the local pilot

The prepared Docker Desktop installation already has Pachyderm 2.12.2 authentication and a dedicated Dex provider. Use the two synthetic accounts on this host only. The checks below use live file receipts and temporary review trees. They never deploy an application or call a model.

## Start the existing installation

From the Agent Manager root in each terminal, select the same private runtime. Use the prepared Python 3.11+ host and the binaries under `$RUNTIME/bin`. The helpers use `$RUNTIME/kube/config`, context `docker-desktop`, and namespace and Helm release `pam-e237-pilot`. Leave global Kubernetes and Pachyderm contexts unchanged.

```sh
umask 077
export RUNTIME="$PWD/.runtime"
```

In terminal one, check status. Run `resume` only if the pilot is paused. It starts storage, Dex and pachd. Leave `forward-auth` in the foreground. It includes the ordinary pachd forward, so stop any earlier `forward` for this pilot first.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" status
sh ops/pilot-cluster.sh "$RUNTIME" resume
sh ops/pilot-cluster.sh "$RUNTIME" forward-auth
```

In terminal two, keep the Dex forward running.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" forward-oidc
```

| Loopback port | Purpose |
| --- | --- |
| 30650 | Pachyderm gRPC |
| 30600 | Pachyderm S3 gateway |
| 30657 | pachd authorization code callback |
| 15556 | Dex HTTPS through service port 5556 |

Keep the forwards on `127.0.0.1`. The local gRPC, S3 and callback connections use plaintext. Verify the trusted host and service targets before login. The helpers check the cluster and deployment IDs in `$RUNTIME/native/cluster.json`. The operator's private Pachyderm config is `$RUNTIME/native/admin.json`. Use it only as a process-specific `PACH_CONFIG` for authorized administration. The commands below select their own configurations.

## Verify the two sessions

pachd uses the direct HTTPS issuer `https://pam-dex.pam-e237-pilot.svc:5556/dex`, client `pam-pachd`, verified email and the callback `http://127.0.0.1:30657/authorization-code/callback`. The login helper trusts the pinned Dex certificate in `$RUNTIME/native/oidc/ca.crt` over `https://127.0.0.1:15556`. The embedded identity service's connector inventory cannot validate this configuration.

Keep the runtime, `native` and `native/oidc` directories operator-owned with mode 700. Keep credentials and session files at mode 600. Never print or share their contents, login URLs, callback codes or raw authentication configuration.

In terminal three run `cd harness`. **If both sessions already exist, start with the review check below.** For a missing session, run only the corresponding login command. It uses the existing private login profile, checks the live user and expiry, then publishes `native/<name>-session.json`. Expect `session_verified`.

```sh
python3 -B -S -m pach_harness.local_login --runtime "$RUNTIME" --name reviewer
python3 -B -S -m pach_harness.local_login --runtime "$RUNTIME" --name peer
```

To replace a still-valid session for the same user, append `--replace` to that user's command. Replacement checks both identities and updates the local file. Treat the earlier session as valid until expiry or verified revocation. If identity, expiry, deployment or trust checks fail, stop and resolve the mismatch with the pilot operator. Do not bypass checks with an admin session.

| Account | Review tenant | Assigned project |
| --- | --- | --- |
| `reviewer` | `synthetic` | `pam-d-81ee394d61` |
| `peer` | `peer` | `pam-d-336da8d4ef` |

Each account has `projectViewer` on its project and `repoReader` on `tasks` and `review-notes`. The following operator check uses the administrator identity to verify provider configuration. Each file check uses the corresponding user session and the original case's pinned `/receipt.json` commit and digest.

```sh
python3 -B -S -m pach_harness.native_review --runtime "$RUNTIME"
```

Expect two successful checks. Each account reads its own receipt through PFS and S3. Both interfaces deny the other project's receipt. The temporary review feed denies the other tree and rejects a subsequent read after local policy revocation. This tests feed revocation separately from user session revocation.

**Foreign metadata remains visible.** On this release, project and repository inspection can return metadata even without grants. Check `foreign_metadata_visible` and the file denials separately. These checks cover specific reads. They do not establish mutation denial or authorize dispatch.

## View the authenticated six-agent run

The prepared pilot also has one real tree in `pam-tree-59958b9891`. Its host-owned review policy admits the synthetic reviewer account only. That account has `projectViewer` and no file roles on this project. The peer has no project grant here. These permissions are independent of the receipt-test projects above.

From `harness` on the trusted workstation, run the following after verifying your session. The profile switch selects a local session file. Never accept that switch from a browser or a model. This is an operator command with access to both pilot profiles.

```sh
python3 -B -S -m pach_harness.native_console --runtime "$RUNTIME" --project pam-tree-59958b9891 --name reviewer --export
python3 -B -S -m pach_harness.native_console --runtime "$RUNTIME" --project pam-tree-59958b9891 --name reviewer --after 23
```

The first command checks the project and five repositories on every read. It reports six agents, 26 events, three jobs and six file references. Open `$RUNTIME/pam-tree-59958b9891/observer-26.html` locally. The second command reports the three remaining events. A missing policy, an unrecognized case, an expired session or a role mismatch blocks a new read. The command never mints credentials. It checks the native user and the private `native/<project>-review.json` policy against the single run in the original database.

The [redacted synthetic export](../evidence/Native-Review-Console.html) is an offline copy. Revoking access blocks future requests but cannot recall existing copies. In the live exercise a peer read failed, removing the reviewer's project role blocked a poll at version 26, and restoring it allowed the three-event catch-up. Both users were denied the sampled Capacity report through PFS and S3.

## Check the original evidence with temporary robots

From `harness`, run these operator checks only with the original private case records present. Both **create and revoke temporary robot credentials and change repository grants**. They leave the original commits and jobs in place.

```sh
python3 -B -S -m pach_harness.native_dispatch --runtime "$RUNTIME" --readback
python3 -B -S -m pach_harness.native_pilot --runtime "$RUNTIME" --audit
```

- Readback compares three reports and three jobs from `pam-live-03` with [the recorded result](../evidence/readback.json). Expect `matched` and `session_revoked` to be true.
- Audit tests four temporary readers across `pam-live-02` and `pam-live-03`. Each can read its own report. Sibling and foreign report reads must fail through PFS and S3. The audit checks denial again after removing each grant, then verifies session revocation. Treat an outage or interrupted cleanup as unresolved.

To run a new synthetic job with a project-scoped robot, follow [dispatch recovery](recovery.md) with `--native`. Only execution needs the VM gateway. A recorded completion uses `--restore` without `--native`.

## Pause when idle

Check that all runs have ended and the dispatch workers are stopped. Stop both foreground forwards with Ctrl+C and stop the VM gateway if you started it. From the Agent Manager root, pause the workloads and confirm status. The helper retains the PVCs, node data and private host files.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" pause
sh ops/pilot-cluster.sh "$RUNTIME" status
```

## Fresh disposable installation only

**Do not reactivate this installation.** For a separate, uninitialized disposable pilot, the operator command from `harness` is `python3 -B -S -m pach_harness.native_setup --runtime "$RUNTIME" --activate`. It changes cluster authentication. Activation precedes the `local_provider` install and configure phases. Provider installation rolls pachd to install Dex trust, so re-establish its forward before configuration. A new cluster needs its own projects, grants and private records.

For a fresh install, use `umask 077` before creating the runtime. The runtime, bin and kube directories and the two executables must have mode 700. The dedicated kubeconfig must have mode 600. Verify that the two binaries are regular files. The setup check accepts the Docker Desktop hostname on port 6443 or the local kind API on a nonprivileged loopback port. It requires the kubeconfig CA and matches the pachd deployment ID. Keep the default project empty and retain the exact pinned pilot release.

Use a trusted host with OpenSSL and `htpasswd` available. With the pachd forward established, run the following once from `harness` on the fresh pilot.

```sh
python3 -B -S -m pach_harness.native_setup --runtime "$RUNTIME" --activate
python3 -B -S -m pach_harness.local_provider --runtime "$RUNTIME" install
```

If activation or installation stops partway, preserve the private recovery files and inspect the existing state before taking further action. Never repeat activation to recover credentials. The bootstrap command was tested with fixtures. The prepared pilot was activated directly through pachctl before the helper was implemented.

After the pachd rollout, re-establish `forward-auth` and start `forward-oidc` from the repository root in their own terminals. Configure the direct issuer from `harness` with the following command.

```sh
python3 -B -S -m pach_harness.local_provider --runtime "$RUNTIME" configure
```

The native login command reads one private profile per account. Login does not authorize a user to view a project. The case names and grants in this guide belong to the prepared installation. Fresh installations must provision their own cases and update the operator's scope mapping and checks.

## Inspect the completed host cases

Use the [host handoff](host-step.md) for new cases. For the prepared installation, run these commands from `harness` after the checks above. The two profile names select existing private workstation sessions. Never let an untrusted caller select another person's profile.

```sh
python3 -B -S -m pach_harness.native_console --runtime "$RUNTIME" --host-step --project pam-tree-2464ba8829 --name reviewer --export
python3 -B -S -m pach_harness.native_console --runtime "$RUNTIME" --host-step --project pam-tree-0fe9198965 --name peer --after 4
python3 -B -S -m pach_harness.host_readback --runtime "$RUNTIME" --project pam-tree-0fe9198965
```

The [400m view](../evidence/Host-HOLD-Console.html) and [600m view](../evidence/Host-PASS-Console.html) each cover a coordinator, a Capacity child and eight turns. Each assigned user held only projectViewer in the relevant project. Both readers were denied direct report reads via PFS and S3. Swapping users or temporarily removing the assigned role denied new Console reads. The grants were restored after each test. An existing offline export remains readable after revocation. [Job verification](host-readback.md) is a separate operator command that needs authority to issue and revoke a temporary reader.

## Operational limits

The pinned Dex TLS certificate lasts 90 days. Plan certificate replacement before it expires. The deployment uses an immutable provider configuration and a local SQLite PVC. The public certificate is mounted in pachd by a Deployment patch outside Helm values. Verify that mount and issuer discovery after chart changes. If an upgrade removes the mount, verify the new release and provider, use the `local_provider` action `trust` only with the original provider state and absent mount, then re-establish the pachd forward. No host-wide trust store is modified.

This pilot assumes exclusive control of the loopback forwards. The S3 signature carries a sensitive session identifier. Anonymous denial checks cannot authenticate a plaintext listener. Never use these credentials against a shared host or arbitrary endpoint. The native `repoReader` role includes pipeline-reader administration. A production read-only Console must keep native credentials behind its service boundary.
