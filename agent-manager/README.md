# Pachyderm Agent Manager · integration build

**Open [the review Console](evidence/Pachyderm-Live-Console.html)** in a browser. Select Capacity in the tree to see why the coordinator held CHG-1842. Open an event for the OpenShell receipt, then compare the source report with the output in PFS files and PPS jobs. The example needed 500m CPU and had 400m available. No staging change was attempted.

This build connects a first-party Python harness to Pachyderm 2.12.2 and OpenShell 0.1.10 on Apple silicon. The harness builds separately from the Pachyderm binaries. Run these commands from the standalone repository root or from the agent-manager directory in the Pachyderm fork. The integration uses real services and a scripted decision source. A separate model-compatible demo in [harness](harness/README.md) uses simulated services. No model API key, payment or remote deployment is needed to inspect the recorded run.

## Authenticated worker dispatch

The [dispatch exercise](ops/dispatch.md) runs a separate synthetic capacity check. A PPS worker authenticates with a temporary certificate and registers a task against the pinned input and pipeline revision. The manager checks the worker's output against the stored receipt and direct provenance before releasing a SQL delivery. The broker checks both IDs before consuming the claim and starting the isolated task.

[Recorded dispatch evidence](evidence/dispatch.json) shows one reservation, one delivery, one claim and a deleted sandbox. The worker could not claim and the manager could not register. A duplicate registration returned the original receipt. Substituting either ID left the valid claim available. The task returned HOLD with a 100m CPU shortfall. The live service used a disposable SQLite volume and temporary certificates. The record is unsigned, separate from the earlier signed tree. It establishes no external deployment result. The offline suite checks the consistency of the saved example.

## Persistent dispatch recovery

[Run the recovery exercise](ops/recovery.md) on the isolated Docker Desktop pilot. The [unsigned recovery records](evidence/recovery.json) cover three distinct synthetic PPS jobs. Each consumed one claim, returned HOLD with a 100m CPU shortfall and recorded disposal of a different OpenShell microVM.

| Interruption | Live result |
| --- | --- |
| Dispatch pod replaced twice | The same PVC preserved the release and then the claim. A dropped completion response was reconciled from the ledger. The reviewer saw an unknown outcome until the result was recorded. |
| Host exited after saving the release | A fresh process verified the stopped PPS job and its original inputs before claiming. The original run had stopped at a rejected duplicate input in the peer fixture. |
| Release response dropped before the host recorded a delivery ID | The host used its saved native proof and confirmed that the ledger already held an unclaimed delivery. It recovered the ID without resubmitting the job. |

Fresh credentials recovered all three results. The first two also matched after all pilot pods were scaled to zero and brought back up with the VM gateway off. The ledger fences older writers on the same SQLite file. This does not cover node or volume loss. The private host journal is required to reconcile a consumed claim. Missing results stay on hold.

**Authentication boundary.** The live dispatch API enforced a pinned certificate, URI, tenant, project and role. A synthetic peer shared the project name, dispatch ID and attempt ID with a separate input. It registered but never received a delivery. Cross-tenant operations and a revoked observer returned HTTP 403. This peer had no native Pachyderm account. The native preflight returned `auth_inactive`. [Release remains on hold](planning/isolation-gates.md) pending authenticated PFS, S3 and project checks.

## Original six-agent pilot

| Measured scope | Result |
| --- | --- |
| Three synthetic trees | Six agents per tree, including two grandchildren. 78 distinct sandbox IDs across 78 turns. All had deletion receipts. |
| Three reports per tree | Capacity, Recovery and Coordinator wrote one report each in their own PFS repos. Nine PPS jobs verified across three runs. |
| Latest run | Project `pam-live-03`, 26 decisions and tool operations, 36 journaled calls including provisioning, no unresolved calls. |
| Restart check | After pausing and resuming the Kubernetes workloads, a new Python process read the three reports and three results by ID. The readback matched byte for byte. |
| Regression checks | 192 tests passed on each of Python 3.11.10, 3.12.10, 3.13.5 and 3.14.2. Helm template validation covered 24 namespaced resources. |
| Current status | The dedicated local release is paused. Its PVCs and node data remain. Both gateways and the port forward are stopped. |

OpenShell runs the packaged planner once per turn with scoped JSON input. The host validates a single requested tool, selects the actor, enforces subtree access and performs the operation. Agents receive no cluster credentials. Decisions interleave on one scheduler. A receipt links each event to its sandbox. The human reviewer sees a public purpose and recorded result.

The host counts words and lines and hashes the source file. The fixed PPS transform copies that packet to its output. Verification checks the expected job, full packet, spec revision, datum counts, direct provenance and file digest. This proves transport and lineage. An authenticated worker registrar, broker delivery, remote model execution and deployment confirmation are still open. The first tree used the BusyBox 1.36.1 tag. The next two pinned the observed image digest. Docker Desktop's kernel could not meet the sandbox isolation requirement, so the successful runs used the OpenShell microVM driver.

## Verify the evidence offline

Use Python 3.11+ and OpenSSL. From this directory run

```sh
cd harness
python3 -B -m pach_harness.archive verify ../evidence/signed --trusted-key ../evidence/verify-public.pem
python3 -B -S -W error -m unittest discover -s tests -q
python3 -B -m pach_harness.catalog --live
```

The expected archive result has verified integrity, complete recorded coverage, no gaps and unknown target effect. The [signed directory](evidence/signed) covers the projected snapshot. [Readback](evidence/readback.json), [call journal metadata](evidence/calls.json) and the HTML are supplemental. The public key is included for this exercise. Its SHA-256 fingerprint over DER SubjectPublicKeyInfo is `f8055300645bedd5dd7ad9b98e0b91ca263bd0f398deb961ae23d4d4c25b5ba8`. The disposable private key was removed after signing. A key bundled with a package cannot establish independent custody. See [offline review](ops/archive.md).

## Resume the prepared local installation

Git excludes private `.runtime` state, including local links to an existing installation. On a fresh clone, follow the environment setup below. Run the following commands from the agent-manager directory in separate terminals. This setup is for a dedicated Docker Desktop cluster using **synthetic data only**. Pachyderm authentication is disabled. Other pods with network access could reach it. Keep it paused when idle.

```sh
export RUNTIME="$PWD/.runtime"
sh ops/pilot-cluster.sh "$RUNTIME" resume
sh ops/pilot-cluster.sh "$RUNTIME" forward
```

To check the recorded commits, use a second terminal. No gateway is needed for this read-only operation.

```sh
export RUNTIME="$PWD/.runtime"
cd harness
python3 -B -m pach_harness.reconcile --runtime "$RUNTIME" --project pam-live-03
```

To run another synthetic tree, start the microVM gateway in a dedicated terminal and leave it running.

```sh
sh ops/start-vm.sh "$PWD/.runtime"
```

From another terminal run `export RUNTIME="$PWD/.runtime"` and `sh ops/start-vm.sh "$RUNTIME" register`. Follow the [integrated runbook](ops/integration.md) with a fresh project. The new run writes only within its project and private runtime. Keep the project name. Never retry an unconfirmed submission under a new ID. Reconcile it first.

After checking that no run is active, stop the two foreground processes with Ctrl+C. Run `sh ops/pilot-cluster.sh "$PWD/.runtime" pause` and inspect `status`. The helper recognizes the original test controllers and refuses to scale unknown workers. Review any extra pipelines before pausing. No namespace, PVC or node directory is deleted.

## Prepare a fresh environment

Use a disposable Apple silicon Docker Desktop cluster with a `desktop-worker` node, the default dynamic storage class and no existing pilot namespace or node data. Supply Helm 3, Python 3.11+, PyYAML or Python yq and jq, OpenSSL, e2fsprogs including mke2fs, debugfs, e2fsck and resize2fs, and host virtualization. [Stack lock](ops/stack.lock.json) records release archive checksums, observed container IDs and tested versions. Other than the fixed task image, the chart uses versioned tags. Verify what Kubernetes actually pulls. No upstream source build was tested.

Use a fresh local directory. The setup helper downloads and verifies six tools or archives in that directory. It does not install into the global PATH. The local kubeconfig can contain client credentials. Keep it private.

```sh
set -eu
umask 077
export RUNTIME="$PWD/.runtime"
python3 -B ops/prepare.py "$RUNTIME"
export PATH="$RUNTIME/bin:$PATH"
mkdir "$RUNTIME/kube"
kubectl config view --context docker-desktop --minify --raw --flatten > "$RUNTIME/kube/config"
export KUBECONFIG="$RUNTIME/kube/config"
kubectl --context docker-desktop get nodes
chart="$RUNTIME/downloads/pachyderm-2.12.2.tgz"
python3 -B ops/verify-chart.py "$chart"
helm install pam-e237-pilot "$chart" --kube-context docker-desktop --namespace pam-e237-pilot --create-namespace -f ops/pilot-values.yaml --wait --timeout 6m
sh ops/pilot-cluster.sh "$RUNTIME" forward
```

Use the gateway commands above, then the [integrated runbook](ops/integration.md). The VM driver needs a short private state path in the temporary directory. A new VM installation generates local mTLS certificates and writes its own configuration. The macOS prerequisite script was checked with cached release archives. The live cluster was installed with the same chart and values. The full clean-machine setup remains unqualified.

## What the next build needs

[The 41-ticket tracker](planning/backlog.csv) retains original owners, prerequisites and acceptance criteria. [Team handoff](planning/team.md) groups the next work by specialty. Two tickets (B18 and B19) meet their functional checks on the synthetic pilot. Fourteen have partial live evidence, fourteen have offline implementation or test evidence, six remain queued and five are blocked by prerequisites. Pilot verification does not qualify this build for production.

Next, qualify native identity and direct access denials, cancellation and orphan reconciliation. Test distributed ownership and backup rollback separately. Keep target writes disabled. Connect an approved live model only after those boundaries are tested. Evaluate both a passing quota and a shortfall.
