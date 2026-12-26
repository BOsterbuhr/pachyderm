# Run one brokered capacity check

**Historical, disposable setup only.** The prepared cluster now requires [native authentication](native-auth.md). Use [the authenticated recovery exercise](recovery.md) instead of the legacy command below. Never disable authentication to repeat this example.

The [dispatch demo](../harness/pach_harness/dispatch_demo.py) uses a real PPS worker to register one synthetic task. The host verifies the worker's receipt, claims one delivery and runs a fixed calculation in a fresh OpenShell microVM. **Expect HOLD with a 100m CPU shortfall.** No model or staging service is contacted.

This exercise writes to Kubernetes and Pachyderm. Only the capacity check is read-only. The [six-agent tree](integration.md) is a separate exercise that copies packets through PPS. Its projects, readback command and archive format do not apply here.

## Before starting

Follow the [installation and startup instructions](../README.md) first. Keep the pachd forward and the registered `pam-vm` gateway running. Use one operator on the dedicated Apple silicon Docker Desktop installation. **Pachyderm authentication is disabled.** Other pods can reach pachd. Use only the supplied synthetic task.

- Set `RUNTIME` to the same absolute, private directory used for startup. The demo reads its `kube/config`, `bin/kubectl`, `bin/pachctl`, `os10/bin/openshell` and gateway registration under `home`.
- Use Python 3.11+ and an `openssl` executable supporting P-256 certificates on PATH. The [tested stack](stack.lock.json) uses Kubernetes and kubectl 1.36.4, Pachyderm server and CLI 2.12.2, OpenShell CLI, gateway and VM driver 0.1.10, and a digest-pinned Python image.
- Verify the `docker-desktop` context, `pam-e237-pilot` namespace and Helm release, and `desktop-worker` node. Confirm that `127.0.0.1:30650` forwards to this release's pachd. Version checks alone cannot identify the target. Leave `127.0.0.1:18443` free for the demo.

## Run once

From the Agent Manager repository root, or the `agent-manager` directory in the fork, run the following in a separate terminal.

```sh
cd harness
python3 -B -S -m pach_harness.dispatch_demo --runtime "${RUNTIME:?Set the absolute runtime directory}"
```

Record the printed project name (`pam-d-` followed by ten hexadecimal digits). Each invocation creates a new project, a `tasks` repository and a version 1 `review-notes` pipeline. The host saves `$RUNTIME/<project>/binding.json` and binds the packet digest, tenant, project, dispatch, attempt, input commit and pipeline spec commit before uploading `/task.json`. The packet contains a digest of the task. The four capacity inputs stay with the host until sandbox execution.

### Who can do what

The temporary dispatch service requires mutual TLS, pins distinct client certificates and accepts only the `synthetic` tenant and generated project. The host generates the test identities and also exercises the worker identity for negative checks. The CA private key and manager private key stay on the host.

| Caller | Endpoint and authority |
| --- | --- |
| PPS worker | The pipeline sets `https://<project>.pam-e237-pilot.svc:8443`. The worker checks the native PPS project, pipeline, spec commit and matching input and output commit IDs. It can only POST to `/v1/register`. It writes `/receipt.json` and exits. |
| Host manager | The demo forwards `https://127.0.0.1:18443` to the dispatch pod on port 8443. Only the manager can bind, inspect, release or claim. Before release the host checks the pinned transform, a successful job with one processed datum, direct provenance and exact receipt bytes against the reservation. |
| OpenShell microVM | After a valid claim, the broker passes fixed Python code and four synthetic numbers. The guest receives no dispatch identity, cluster credentials or PFS mount. |

## Verify the result

Wait for a zero exit and the final line `Verified one reservation, one delivery, one claim and sandbox deletion`. The earlier `Verified and released` line only confirms release. Inspect the private `$RUNTIME/<project>/proof.json` locally.

| Field | Expected value |
| --- | --- |
| `proof` | The published commit matches `commit`, `job` and `output_commit`. The spec commit matches the pinned revision. The reservation in `output` matches `state.receipt`. |
| `state` | `state` is `claimed`. Each of `reservations`, `deliveries` and `claims` equals 1. |
| `execution` | The delivery ID matches `proof.delivery_id`, a sandbox ID is present and `deleted` is true. |
| `execution.result` | `decision` is `HOLD` and `shortfall_m` is 100. Growing from three to five replicas requires 500m CPU at 250m each. The fixture has 400m free. |

A claim requires the original binding, reservation ID and delivery ID. The demo requires HTTP 403 for a worker claim and manager registration, and HTTP 409 for a manager claim with either ID substituted. It checks that these denials consume no claim. Identical registration and release return the original reservation and delivery. Repeating a valid claim after execution returns `claimed=false`. These checks run inside the demo. A network failure cannot satisfy a denial check.

## Cleanup and interrupted runs

On normal exit the demo stops its pipeline, closes its own port forward, checks resource UIDs before deleting its pod, Service, ConfigMap and two Secrets, and removes the temporary certificate directory. The project, commits, stopped pipeline and private case files remain. Preserve `binding.json` for the cluster pause helper. Keep all runtime material out of Git.

The service stores reservations, deliveries and claims in SQLite on the pod's `emptyDir`. Deleting the pod discards that database. The local JSON files cannot restore the claim ledger. A claim can succeed before a reply, VM result or proof reaches disk.

- **On timeout or interruption, hold the case.** Never rerun the command as a retry. It allocates a fresh dispatch. Preserve the original IDs and inspect the exact job, commits and any surviving service or gateway records. If the outcome cannot be established, leave it unknown.
- **On cleanup failure,** check the generated project and resource identities individually. Leave changed or unconfirmed resources for operator review. For a pending VM, follow [OpenShell recovery](openshell.md) after the original process stops. A deletion receipt confirms disappearance from inventory. Disk erasure remains unverified.
- **When idle,** confirm the dispatch worker has zero desired and actual replicas. Follow the [shutdown instructions](../README.md) to stop the remaining foreground processes, pause the release and check status. Resolve any unknown or running worker before pausing.
