# Pachyderm Agent Manager · integration build

[Configure a remote model in Console](ops/model-chat.md) and follow its native conversation pipelines under **Agent Manager → Model chat**. Choose agents from the library, monitor streaming answers and usage, pause a run, or branch from a saved checkpoint.

**[Use pachctl through MCP](ops/pachctl-mcp.md)** by running `./pamcodex` from this directory. Native `pachctl_*` tools use the active CLI context and its permissions. Check the target with `pachctl config get active-context` and `pachctl auth whoami` before asking Codex to write data.

**[Deploy Agent Manager with Helm](deploy/README.md)** on an existing Kubernetes cluster from Linux. Use your authenticated Pachyderm and Console installation or follow the [optional Pachyderm bootstrap](deploy/pachyderm/README.md). Run the worker in Kubernetes, connect Codex with `./pamcodex --manager` and verify two turns of a five-agent DAG.

**[Recreate the Mac pilot](ops/separate-cluster.md)** with Docker Desktop, Console, OpenShell and Codex. Start from the matching Pachyderm fork for the Console source and build inputs.

**[Open Agent Manager](http://localhost:4000/manager/)** to create agents, deploy revisions and watch live conversation DAGs. [Test the shared Console and MCP service](ops/agent-platform.md) with `./pamcodex --manager`. This adds `pachyderm_*` workflow tools and checks that the CLI project and cluster match the Manager. The cluster keeps accepted runs after the client disconnects. Run `./pam local start` on the Mac to bring up the Console forward, OpenShell gateway and worker in the background.

**[Create a repository, pipeline and native job through MCP](ops/mcp-native.md)** with the Manager profile. Preview the conversation DAG, follow a job in Console and verify files in its output commit.

**[Run the older client-owned OpenShell agents through MCP](ops/mcp-agents.md)** with `./pamcodex --legacy` or a stdio client configured to launch `./pam mcp`. The model can assemble eight prebuilt agents into native pipelines, reuse the DAG for new messages and inspect verified outputs. Watch the [project DAG in Console](http://localhost:4000/project/pam-chat).

**[Chat with your model](ops/chat.md)** using `./pam chat` on the prepared pilot. Send messages and watch the [conversation DAG in Console](http://localhost:4000/project/pam-chat/conversations). Each chat keeps one native DAG. A new input commit triggers each turn, and the harness adds a pipeline when a new agent joins. Each active agent gets a fresh offline sandbox and saves its exact response as `output.txt` in its output commit. The default shares chat content with `pam-chat` project readers. Use `--local-only` to keep the chat off Console and PFS.

**[Create and run agents in Console](http://localhost:4000/project/pam-agents/agents)** in the local `pam-agents` project. The [quick start](ops/console-agents.md) walks through live output, draft approval and a versioned report. The original six-agent review stays read-only.

**[Open the local Console](http://localhost:4000)** or go directly to [Agent Review](http://localhost:4000/project/pam-tree-59958b9891/agent-review). The [deployment notes](ops/embedded-review.md) cover the six-agent case, sign-in and access limits. The two new [Astra reviews](evidence/astra-reviews.json) used separate projects. The following HTML examples are earlier exports.

**Compare the [400m HOLD](evidence/Host-HOLD-Console.html) and [600m PASS](evidence/Host-PASS-Console.html) reviews.** Select Capacity to see the child’s task, then inspect the coordinator’s public explanation, report reference and PPS job. Two extra replicas require 500m of CPU. The first example is short by 100m. The second leaves 100m free. Neither run deployed anything.

The first-party Python harness connects to Pachyderm 2.12.2 and OpenShell 0.1.10 on Apple silicon. It builds separately from Pachyderm. Run commands here or from the agent-manager directory in the fork. The [simulated services demo](harness/README.md) remains available without a cluster.

## What ran on the pilot

The [host protocol](ops/host-step.md) presented each actor’s tools to the host model one turn at a time. A coordinator requested a Capacity child and inspected its finding. A fresh VM checked each proposed step. Only the trusted host held credentials and called PFS or PPS. Each review used eight distinct VMs, one versioned report and one job. The [PASS record](evidence/host-pass-checks.json) resumed after turn four without repeating the publication. A new reader [verified the stopped pipelines](ops/host-readback.md).

Both roles came from the same host model session. The operator knew the synthetic cases. There is no independent model identity record. The host checks the verdict against the quota and verifies the lineage of the report. The text of an explanation is still a claim. A PASS grants no authority to act.

| Further check | Recorded result |
| --- | --- |
| [Concurrent work](ops/coexist.md) | A separate copy pipeline kept its revision and grants across three jobs. The middle job overlapped a third host review by 1.267 seconds. One operator controlled both projects. |
| [Cancellation](ops/cancellation.md) | A second broker identified and removed an orphaned VM. Replay was refused. The interrupted result remains unknown. |
| [Pipeline upgrade](ops/revision-probe.md) | A reader could not update the pipeline. A writer changed its description after the first job completed. A fresh reader verified both versions after stop, including the job triggered by the update itself. |
| [Recovery](ops/restore.md) | Two isolated restores reproduced nine files. A copy lacking chunks failed the read check. No identity or scheduler state was recovered. |

## Native authentication on the pilot

Open the [authenticated run’s redacted Console](evidence/Native-Review-Console.html) for the 26-turn tree, or [query the actual checkpoint](ops/native-auth.md#view-the-authenticated-six-agent-run) from the trusted host. The reviewer used only `projectViewer` on this tree. Removing the grant stopped the next poll. The peer could not read the tree, and direct access to the sampled report was denied for both users. The exported HTML remains readable offline after revocation.

[Start the prepared installation](ops/native-auth.md) to use the local Dex issuer and Pachyderm authentication. The private operator configuration and both synthetic user profiles stay under the ignored `.runtime/native` directory on this host. Do not copy it into Git or a sandbox.

| Live check | Observed result |
| --- | --- |
| Identity after restart | Anonymous requests failed. Both saved sessions worked after all pilot workloads restarted. Each account signed in again through Dex. |
| Repository isolation | Four temporary robot readers could read their pinned report through PFS and S3. Both interfaces denied foreign and sibling reads. Removing the grant blocked the same file before each session was revoked. |
| Human review | Two users could read their own pinned receipts and separate 22-event test trees. Foreign files, foreign trees and revoked review access were denied. Project and repository metadata remained visible through native inspection. |
| Six-agent workflow | One scoped robot ran a scripted 26-turn tree with 26 distinct deleted microVMs. A fresh reader verified the three reports and three jobs after the pipeline stopped. |
| Dispatch | Two native cases each consumed one delivery and recorded one deleted VM. One survived pod replacements and a full pause. The other recovered a lost release response. |

The [native observations](evidence/native-auth.json) and [native tree](evidence/native-tree.json) are unsigned synthetic samples. The [original signed snapshot](evidence/signed) predates native authentication. The [original Console](evidence/Pachyderm-Live-Console.html) displays that signed run. The two host examples at the top of this page have separate, unsigned records. The two 22-event reviewer fixtures are separate from the 26-turn checkpoint.

**Release remains on hold.** The native `repoReader` role includes pipeline-reader administration. The application limits observer operations, but raw credentials cannot guarantee a read-only interface. The [fork tests](ops/isolated-auth.md) verified narrower file access and hidden metadata in isolation. The [network trial](ops/network-isolation.md) observed ingress and egress enforcement on temporary pods both within one node and between the two workers. The OpenShell microVM driver ran on the Mac. The Kubernetes sandbox controller and CRD remain absent. No external action or customer data was used.

[Direct permission checks](ops/observer-access.md) found 36 denied file reads across nine native file references. In a [fresh write test](ops/observer-mutation.md) both the project viewer and the peer were denied repository creation and PFS and S3 writes. A temporary writer verified both write paths. No repository roles were granted to the two observers.

The [issuer check](ops/issuer-probe.md) uses two local Dex logins to verify signed identity, audience and native session access. The [key rotation](ops/dex-rotation.md) used a separate disposable issuer. The [review service](ops/view-service.md) maps a client certificate to a native profile and allows scoped search and cursor reads. It runs separately from Pachyderm Console. Its browser tests use intercepted requests. Its live HTTP test rechecks the two native projects, including denial after revoking a certificate.

## Local manager interfaces

- [Companion CLI](ops/companion.md) submits, inspects, suspends and exports runs over loopback mTLS. [Controlled steps](ops/controlled-steps.md) share a single simulation ledger with the [companion review page](ops/controlled-view.md). A pending export leaves no file. Completed summaries are unsigned.
- [Run control](ops/run-control.md) stores revision pins, delegated scopes, leases and budgets in a local SQLite database. [PostgreSQL transactions](ops/manager-db.md) and the [registration bridge](ops/registration-bridge.md) passed an isolated database rehearsal with simulated native commands. The [PostgreSQL pilot](ops/postgres-pilot.md) verified one native worker with companion admission and a single broker claim. The retained listener uses SQLite.
- [Manager v1](ops/envelopes.md) supplies the typed client and compatibility fixtures. The [mTLS step service](ops/tool-service.md) recovered a lost spawn response with one child in the local simulation. The [event ledger](ops/event-ingest.md) reconstructs arrival order and missing events after restart using the original host manifest. These interfaces still need one deployed execution path.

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

The original dispatch exercise used per-call certificate, URI, tenant, project and role checks. Cross-tenant operations and revoked observer reads returned HTTP 403. Native checks were added in a later run. See the [release criteria](planning/isolation-gates.md).

## Original six-agent pilot

| Measured scope | Result |
| --- | --- |
| Three synthetic trees | Six agents per tree, including two grandchildren. 78 distinct sandbox IDs across 78 turns. All had deletion receipts. |
| Three reports per tree | Capacity, Recovery and Coordinator wrote one report each in their own PFS repos. Nine PPS jobs verified across three runs. |
| Latest run | Project `pam-live-03`, 26 decisions and tool operations, 36 journaled calls including provisioning, no unresolved calls. |
| Restart check | After pausing and resuming the Kubernetes workloads, a new Python process read the three reports and three results by ID. The readback matched byte for byte. |
| Regression checks | 192 tests passed on each of Python 3.11.10, 3.12.10, 3.13.5 and 3.14.2. Helm template validation covered 24 namespaced resources. |
| Scope | The results in this table cover the original three trees. The authenticated checks above were run separately. |

OpenShell runs the packaged planner once per turn with scoped JSON input. The host validates a single requested tool, selects the actor, enforces subtree access and performs the operation. Agents receive no cluster credentials. Decisions interleave on one scheduler. A receipt links each event to its sandbox. The human reviewer sees a public purpose and recorded result.

The host counts words and lines and hashes the source file. The fixed PPS transform copies that packet to its output. Verification checks the expected job, full packet, spec revision, datum counts, direct provenance and file digest. This proves transport and lineage. The separate dispatch exercise covers worker registration and broker delivery. Remote model execution and deployment confirmation remain open. The first tree used the BusyBox 1.36.1 tag. The next two pinned the observed image digest. Docker Desktop's kernel could not meet the sandbox isolation requirement, so the successful runs used the OpenShell microVM driver.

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

This dedicated Docker Desktop pilot uses synthetic data. Follow [native authentication](ops/native-auth.md) for the two loopback forwards, account checks and readback. Use [the integrated runbook](ops/integration.md) for a new authenticated tree and [dispatch recovery](ops/recovery.md) for a separate single-task exercise.

Only execution needs a microVM gateway. From the repository root start it in one terminal, then register it in another.

```sh
sh ops/start-vm.sh "$PWD/.runtime"
```

```sh
sh ops/start-vm.sh "$PWD/.runtime" register
```

Keep the original project name and investigate an unconfirmed operation before attempting more work. When idle, stop the foreground processes and use the [pause procedure](ops/native-auth.md#pause-when-idle). Pausing retains the PVCs, node data and private runtime.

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
sh ops/pilot-cluster.sh "$RUNTIME" forward-auth
```

The chart alone starts without native authentication. Follow [fresh activation](ops/native-auth.md#fresh-disposable-installation-only) on the isolated instance before using the gateway commands above and [integrated runbook](ops/integration.md). The VM driver needs a short private state path in the temporary directory. A new VM installation generates local mTLS certificates and writes its own configuration. The macOS prerequisite script was checked with cached release archives. The live cluster was installed with the same chart and values. The full clean-machine setup remains unqualified.

## Engineering status

[The 44-ticket tracker](planning/backlog.csv) retains the owners, prerequisites, observed results and acceptance checks. The [team handoff](planning/team.md) groups the work by specialty. Run the [release check](ops/production-decision.md) for current counts and outstanding evidence. Sixteen tickets meet scoped checks. B04 covers the pinned Go SDK and OpenShell VM lifecycle. B02, B16 and B18–B19 cover native storage, pipeline history and worker handoff. B05, B08, B10, B12, B14 and M01 cover the local contracts, control service, offline regression, replay, CLI and simulated host tools. B06 and B17 include a native worker trial against PostgreSQL. M02 tests [worker takeover](ops/turn-lease.md) on one host with simulated tools. M03 and M04 check [child access](ops/child-handles.md) and [job recovery](ops/handle-job.md) against native services. These checks run separately. A full deployed tree with lease enforcement on native writes remains open. Each row retains its remaining deployment checks. The [baseline comparison](ops/baseline.md) identifies the actual release and fork differences.

The next gates cover full-tree manager recovery, key rotation on the installed issuer, metadata isolation, controller isolation, and an [independently attributed review](planning/model-review.md) with a separately owned pipeline. The [human comparison](planning/blind-review.md) still needs reviewers. The [staging gateway](ops/stage-gateway.md) is a simulation. Neither staging nor production is authorized.
