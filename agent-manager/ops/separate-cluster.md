# Set up Agent Manager on a second cluster

Use this walkthrough for a **fresh, dedicated Docker Desktop Kubernetes cluster on another Apple silicon Mac**. It creates an independent Pachyderm installation with Console, Dex, Agent Manager, an OpenShell worker and the Codex MCP client. Nothing here migrates conversation data or credentials. Use synthetic inputs. The pilot assumes a single trusted operator and trusted cluster peers.

**On EKS, GKE, AKS, OpenShift, Linux, or an existing shared Pachyderm installation, stop before running these commands.** See [What changes on another Kubernetes platform](#what-changes-on-another-kubernetes-platform). The scripts deliberately check a fixed deployment. Changing your active kubectl context cannot retarget them.

## Where the pieces run

| Location | Components and responsibilities |
| --- | --- |
| Target Kubernetes cluster | Pachyderm 2.12.2 stores files and runs one PPS pipeline per deployed agent revision. Dex handles sign-in. Console and Envoy serve the browser. Agent Manager schedules steps and keeps state in its own PostgreSQL database. |
| Target Mac | The supervisor runs the browser port forward, OpenShell VM gateway and agent worker. The worker claims tasks over a private mutual TLS tunnel. A fresh VM handles each attempt. Language agents use a local llama.cpp server on the Mac. |
| Codex on that Mac | `pamcodex` starts a normal Codex session with the Manager's MCP tools. A separate client certificate identifies the model client. Only the human reviewer can approve a gated step. |

The cluster can accept submissions while the worker is offline. They wait for the worker to return. The **Runs** screen shows dependencies between steps. The **pam-chat project DAG** shows the reusable input repositories and agent pipelines. The manager passes the parent references between pipelines.

## 1. Transfer only committed sources

On the **original Mac**, start from the Pachyderm fork containing this guide and the new Console install mode. An archive avoids dependence on any remote branch. Do not copy your working directory, `.runtime`, kubeconfig, database volumes, certificates, or tokens. In particular, a development checkout can have a symlink to another pilot's runtime.

```bash
cd ~/Desktop/GitHub/pachyderm_main/pachyderm
git log -1 --format='%h %s'
git status --short --branch
git cat-file -e HEAD:agent-manager/pamcodex
git cat-file -e HEAD:console/local-pilot/kustomization.yaml
out=$(mktemp -d)
git archive --format=tar.gz --prefix=pam-pilot/ -o "$out/pam-pilot.tar.gz" HEAD \
  agent-manager console src/typescript src/internal/jsonschema/pps_v2
(cd "$out" && shasum -a 256 pam-pilot.tar.gz > pam-pilot.sha256)
echo "$out"
```

Transfer those two files through your trusted file transfer channel to `~/Downloads` on the **second Mac**. The generated TypeScript and schema directories are build inputs. A copy of just the standalone manager will lack those inputs and the Console source. Keep any separately licensed model weights on the authorized host.

On the second Mac, open a fresh terminal and run `bash`. Run one block at a time and stop on the first error. Keep this shell for the numbered steps. The examples use `~/pam-pilot` as a new directory.

```bash
set -euo pipefail
umask 077
cd "$HOME/Downloads"
shasum -a 256 -c pam-pilot.sha256
test ! -e "$HOME/pam-pilot" && test ! -L "$HOME/pam-pilot" || exit 1
(umask 022 && tar -xzf pam-pilot.tar.gz -C "$HOME")
export FORK="$HOME/pam-pilot"
export PAM="$FORK/agent-manager"
export RUNTIME="$PAM/.runtime"
export NS=pam-e237-pilot
cd "$PAM"
test -x ./pamcodex
test ! -e "$RUNTIME"
test ! -L "$RUNTIME"
```

## 2. Check the destination before installing anything

Use Docker Desktop with Kubernetes enabled, the **kind** provisioner, and enough nodes to have a worker called `desktop-worker`. The reference cluster has one control plane, two workers and Kubernetes 1.36.4. It uses the `desktop-linux` Docker context and the `docker-desktop` Kubernetes context. Verify this is the **new** cluster in Docker Desktop. Context names are identical on the two Macs.

Install Python 3.11+ with pip and venv, Helm 3 (reference 3.17.3), Docker Buildx, jq, OpenSSL with `-addext`, Apache `htpasswd` with bcrypt, curl, and Codex CLI. Sign in to Codex on this Mac. For the VM driver, install e2fsprogs (reference 1.47.4) under `/opt/homebrew/opt/e2fsprogs` and enable hardware virtualization. Allow access to the release and image registries, npm and PyPI during preparation. Reserve space for images, VM disks, builds and the optional 4.92 GB GGUF. Keep the Mac awake during runs. On a standard Apple silicon Homebrew installation, `brew install e2fsprogs jq openssl@3` supplies the filesystem tools, jq and OpenSSL. Put the OpenSSL 3 bin directory before the system tools if the system openssl lacks `-addext`.

```bash
test "$(uname -sm)" = "Darwin arm64"
python3 -c 'import sys; assert sys.version_info >= (3,11)'
for tool in docker helm jq openssl htpasswd curl codex; do command -v "$tool"; done
helm version --short
docker --context desktop-linux buildx ls
docker --context desktop-linux ps --format '{{.Names}}' | grep -x desktop-worker
for tool in mke2fs debugfs e2fsck resize2fs; do
  test -x "/opt/homebrew/opt/e2fsprogs/sbin/$tool"
done
if lsof -nP -iTCP:4000,17671,30650,30600,30657,15556 -sTCP:LISTEN; then
  echo "A pilot port is already in use. Identify its owner first."
  exit 1
fi
```

These ports are fixed. Running two copies on the same Mac would also reuse the browser origin. Do not stop any unrelated listeners.

## 3. Prepare the private tools and verify the cluster

`prepare.py` creates its own new directory and checks downloads against [stack.lock.json](stack.lock.json). It installs the Darwin arm64 pachctl, kubectl, OpenShell 0.1.10 executables and the **2.12.2 release chart**. For a fully populated, trusted archive cache you may append `--cache /path/to/cache` to this first command. If a download fails, inspect the partial runtime before starting over.

```bash
python3 -B -S ops/prepare.py "$RUNTIME"
mkdir -m 700 "$RUNTIME/kube"
"$RUNTIME/bin/kubectl" --context docker-desktop config view --minify --flatten --raw \
  > "$RUNTIME/kube/config"
chmod 600 "$RUNTIME/kube/config"
export PATH="$RUNTIME/bin:$PATH"
export KUBECONFIG="$RUNTIME/kube/config"
unset PACH_CONFIG PACHD_ADDRESS PAM_MANAGER_PORT
test "$(kubectl config current-context)" = docker-desktop
kubectl --context docker-desktop get nodes -o wide
kubectl --context docker-desktop wait --for=condition=Ready node/desktop-worker --timeout=90s
kubectl --context docker-desktop get storageclass
kubectl --context docker-desktop get namespaces
kubectl --context docker-desktop get pv
helm --kube-context docker-desktop list --all-namespaces
```

The redirected kubeconfig contains credentials. Keep the redirection in place and never print or commit it. Confirm a fresh worker with no prior `/var/pam-e237-pilot/pachd` data, no existing pam-e237-pilot namespace, and a working default dynamic StorageClass named `standard`. Stop if an existing pilot, volumes or unexpected workloads are present. Do not reuse a hostPath after deleting a namespace.

Create a private tools environment for YAML parsing and download the Linux ARM64 wheels for the Manager container. The driver check rejects missing or changed wheel bytes. The worker and model clients do not need a system psycopg install.

```bash
python3 -m venv "$RUNTIME/tools"
"$RUNTIME/tools/bin/python" -m pip install PyYAML
"$RUNTIME/tools/bin/python" -m pip download --dest "$RUNTIME/pydb" \
  --only-binary=:all: --no-deps --platform manylinux_2_28_aarch64 \
  --implementation cp --python-version 3.12 --abi cp312 \
  psycopg==3.3.11 psycopg-binary==3.3.11 typing-extensions==4.16.0
(cd harness && python3 -B -S -c 'from pathlib import Path; from pach_harness.postgres_config import driver_payload; driver_payload(Path("../.runtime"))')
export CHART="$RUNTIME/downloads/pachyderm-2.12.2.tgz"
"$RUNTIME/tools/bin/python" -B ops/verify-chart.py "$CHART"
```

Expect the chart checksum, strict lint and 24 namespaced resources to pass. Use [pilot-values.yaml](pilot-values.yaml) unchanged. The chart in the development fork has a different version. The release starts with authentication, Console, proxy, ingress and Loki disabled. Keep the dedicated cluster isolated while you activate auth.

## 4. Build the Console and stage the images

Build **before** bootstrapping the cluster so a failed image download leaves no unauthenticated service running. Run these commands in the main shell on the target Mac. The Console image tag and the Manager base tag are checked by the installer. Build the latter from the relay Dockerfile for its Python runtime and Linux pachctl. The new Console does not run a historical review relay.

```bash
cd "$FORK"
docker --context desktop-linux buildx build --builder desktop-linux --load \
  --platform linux/arm64 --build-context protos=src/typescript \
  --build-context schemas=src/internal/jsonschema/pps_v2 \
  -f console/local-pilot/Dockerfile -t pam-console:agents-live-1 console

docker --context desktop-linux run --rm --network none -e PACHD_ADDRESS=127.0.0.1:30650 \
  --entrypoint node pam-console:agents-live-1 -r module-alias/register \
  -e "require('./dist/index.js'); process.exit(0)"

work=$(mktemp -d "$RUNTIME/relay.XXXXXXXX")
mkdir "$work/pach_harness"
cp "$PAM"/harness/pach_harness/*.py "$work/pach_harness/"
curl -q -fsSL --proto '=https' --proto-redir '=https' \
  https://github.com/pachyderm/pachyderm/releases/download/v2.12.2/pachctl_2.12.2_linux_arm64.tar.gz \
  -o "$work/cli.tar.gz"
docker --context desktop-linux buildx build --builder desktop-linux --load \
  --platform linux/arm64 -f console/local-pilot/Relay.Dockerfile \
  -t pam-console-relay:pilot-1 "$work"

envoy=envoyproxy/envoy@sha256:16a413173825f480637655f46ddb8ad241482b3dd0e633b20eedf6a9afbb6f0d
docker --context desktop-linux pull --platform linux/arm64 "$envoy"
docker --context desktop-linux tag "$envoy" envoyproxy/envoy:v1.32.6
docker --context desktop-linux save pam-console:agents-live-1 envoyproxy/envoy:v1.32.6 |
  docker --context desktop-linux exec -i desktop-worker \
    ctr -n k8s.io images import --platform linux/arm64 -
docker --context desktop-linux pull --platform linux/arm64 \
  "$(jq -r .python_guest "$PAM/ops/stack.lock.json")"
cd "$PAM"
```

The source extraction uses a temporary 022 umask so the non-root Console container can read its build inputs. All private setup steps use 077. The relay build checks the Linux CLI archive hash. Keep `pam-console-relay:pilot-1` in Docker's cache for the offline Manager build. The Kubernetes worker also needs registry access for Pachyderm, Dex and the pinned Python image. Docker Desktop's host cache and the worker's containerd cache are separate.

### Optional language agents

The five data agents can run without Llama. To run the planner, analyst or reviewer, use an authorized copy of Llama 3.1 8B Instruct Q4_K_M. Replace the path below with your actual GGUF. The installer verifies 4,920,738,944 bytes and SHA-256 `667b0c1932bc6ffc593ed1d03f895bf2dc8dc6df21db3042284a6f4416b06a29` and installs the pinned llama.cpp b13723 build. Omit `--model-file` to look for that exact blob in the local Ollama cache.

```bash
python3 -B -S ops/prepare-chat-model.py --runtime "$RUNTIME" \
  --model-file "$HOME/Downloads/model.gguf"
```

The worker starts inference on demand. No persistent Llama listener or provider key is required.

## 5. Install Pachyderm and activate authentication once

In the main shell, create the namespace explicitly. Creation must fail if it already exists. Do not substitute `upgrade --install` for a first install.

```bash
cd "$PAM"
kubectl --context docker-desktop create namespace "$NS"
helm --kube-context docker-desktop install "$NS" "$CHART" \
  --namespace "$NS" -f ops/pilot-values.yaml --hide-notes --wait --timeout 10m
kubectl --context docker-desktop -n "$NS" get pods,pvc -o wide
kubectl --context docker-desktop -n "$NS" rollout status deployment/pachd --timeout=180s
```

Check that the two 1 GiB claims for etcd and PostgreSQL are bound, pachd is ready and runs on `desktop-worker`. The local object path is `/var/pam-e237-pilot/pachd`. A zero-replica `pachw` deployment can be normal while idle.

**Terminal B** on the second Mac handles the trusted pachd forward. Keep it open. This command uses the private kubeconfig directly.

```bash
cd "$HOME/pam-pilot/agent-manager"
sh ops/pilot-cluster.sh "$PWD/.runtime" forward-auth
```

Wait for ports 30650, 30600 and 30657 on 127.0.0.1. In the **main shell**, run the activation once against this empty, dedicated pilot. It checks the release, server and deployment ID, writes recovery material to the new runtime, activates auth and checks the initial grant changes.

```bash
cd "$PAM/harness"
python3 -B -S -m pach_harness.native_setup --runtime "$RUNTIME" --activate
python3 -B -S -m pach_harness.local_provider --runtime "$RUNTIME" install
```

Expect confirmation of anonymous rejection and default grant removal, followed by a successful provider install. **If activation stops, preserve `.runtime/native` and inspect the partial state. Never repeat activation or delete the saved credentials to get past a refusal.** The local Dex install creates new test accounts and patches pachd's trust mount. It restarts pachd.

**Terminal B** — stop only the old port forward with Ctrl+C if still attached. Run its `forward-auth` command again. **Terminal C** — start the CLI issuer forward.

```bash
cd "$HOME/pam-pilot/agent-manager"
sh ops/pilot-cluster.sh "$PWD/.runtime" forward-oidc
```

Once port 15556 is listening, use the **main shell** to configure the issuer and provision the project.

```bash
cd "$PAM/harness"
python3 -B -S -m pach_harness.local_provider --runtime "$RUNTIME" configure
cd "$PAM"
python3 -B -S ops/chat-project.py --runtime "$RUNTIME"
```

The project provisioner creates `pam-chat`, grants the reviewer project and repo read access, creates a project writer robot with a 720-hour token, and stores its private publisher profile. It refuses an existing project, profile or ingress key. No older project or example database is needed.

## 6. Register Console and install the Manager

In the **main shell**, keep the pachd forward running. Render the fresh Console resources first. The server-side dry run must pass before registering the OAuth client. The new `--manager-only` path registers the `pam-console` client with the dedicated issuer, keeps the original configuration available and switches Dex to the new configuration. Dex restarts, so Terminal C's forward may exit. You can close it after configuration.

```bash
cd "$FORK"
kubectl --context docker-desktop -n "$NS" create --dry-run=server -k console/local-pilot
python3 -B -S console/local-pilot/prepare.py --runtime "$RUNTIME" --manager-only
kubectl --context docker-desktop -n "$NS" create -k console/local-pilot
kubectl --context docker-desktop -n "$NS" rollout status deployment/console --timeout=180s
kubectl --context docker-desktop -n "$NS" get pods -l app=console
```

Expect **2/2** ready containers, Console and Envoy. The raw `pilot.yaml` and legacy `agents-rollout.py` are for different installations. They can require a private historical review or replace the expected Envoy configuration. Leave both alone.

```bash
cd "$PAM"
python3 -B -S ops/platform-install.py
kubectl --context docker-desktop -n "$NS" get deploy,svc,pvc
kubectl --context docker-desktop -n "$NS" get pods -l app=pam-manager
```

Expect **Manager ready** and **Console route ready**. The installer builds the Manager image, imports it into the ARM64 worker, issues distinct worker and client certificates, and adds `/manager/` to Console. Check the `pam-manager` pod has two ready containers and a bound 2 GiB PVC on `standard`. Its PostgreSQL sidecar is separate from Pachyderm's database. The Dex claim is 128 MiB. Keep the Manager's ports inside the cluster. Console uses 8080, the native transform calls 8081, and worker and MCP tunnels use 8082 with mutual TLS.

Close the bootstrap forwards in B and C with Ctrl+C. The supervisor manages the connections needed for regular runs.

## 7. Register OpenShell once, then start the worker

**Terminal B** starts the first VM gateway in the foreground. It creates local certificates and VM state under the target's private home and temporary storage.

```bash
cd "$HOME/pam-pilot/agent-manager"
sh ops/start-vm.sh "$PWD/.runtime"
```

In the **main shell**, register that gateway as `pam-vm`. The registration command also reads gateway information. Keep its output private.

```bash
cd "$PAM"
sh ops/start-vm.sh "$RUNTIME" register >/dev/null
```

After registration succeeds, press Ctrl+C in **Terminal B** to release port 17671. Wait for that listener to exit. Then start the detached supervisor in the **main shell**.

```bash
./pam local start
./pam local status
curl -fsS http://localhost:4000/health >/dev/null
curl -fsS http://localhost:4000/auth/config >/dev/null
curl -fsS http://localhost:4000/manager/ | grep -q '<title>Agent Manager'
```

Expect `supervisor online • console online • gateway online • worker online`. If the gateway is online but the worker is offline, check registration, VM support and the worker certificate. A healthy port alone does not prove that a VM can execute a task.

## 8. Verify a real run in Console

1. Open [Agent Manager](http://localhost:4000/manager/) on the target Mac. Keep `localhost` in the URL for the OAuth callback. Choose **Sign in to Console**. Use `reviewer@pam.local` and the newly generated test password. To copy it on this Mac, run `jq -j .password "$RUNTIME/native/oidc/reviewer.json" | pbcopy`. After pasting, clear the clipboard with `pbcopy < /dev/null`.
2. In **Agents**, wait for the eight built-in revisions to finish deploying. The manager seeds `record`, `profile`, `statistics`, `quality`, `report`, `planner`, `analyst` and `reviewer`. A new cluster starts with no saved workflows. A deployed language pipeline still needs a worker with Llama available.
3. Go to **Overview → New run**. Under **Run with**, choose **Example · Data review**. Paste the JSON below and select **Start run**.

```json
[{"region":"west","amount":10},{"region":"east","amount":30},{"region":"east","amount":20}]
```

Watch the five steps in **Runs**. The three middle steps are eligible together. The local worker can run up to two VM tasks concurrently and serializes local language inference.

```mermaid
flowchart TD
    A[Record] --> B[Profile]
    A --> C[Statistics]
    A --> D[Quality]
    B --> E[Report]
    C --> E
    D --> E
```

Open the statistics step and check `amount` has count 3, mean and median 20, minimum 10 and maximum 30. Check for zero duplicates and zero missing fields in the quality step. Inspect the job, VM receipt, input and output commit IDs, and files. A successful end-to-end run has five verified results. Each output commit contains `output.txt`, `agent.json` and `digest.txt`. A job appearing on the graph only proves that the job exists.

Open [pam-chat](http://localhost:4000/project/pam-chat) in another tab. Use **Follow up** in Manager with the same conversation and latest DAG, changing the final amount to 50. The new mean should be 30. Verify that a given step reuses the same pipeline name with a new input and output commit. Reopen the first run and verify its result remains 20.

## 9. Connect Codex and have it create an agent

In the main shell, verify which server the launcher selects before starting Codex.

```bash
cd "$PAM"
test -f "$RUNTIME/native/platform/manager/tls.crt"
./pamcodex mcp get pachyderm --json |
  jq -e '.enabled and .transport.args == ["platform"]'
./pamcodex
```

Type `/mcp` in Codex and check for `pachyderm` with 19 tools. Ask it to call `pachyderm_state`. Confirm the broker is online. If the CLI shows `mcp` instead of `platform`, it selected the older client-owned service. Check the checkout path and client profile. Other MCP clients can start the absolute path of the fresh checkout's `pam` executable with the single argument `platform` and the same private kubeconfig.

For the following six-step run, first confirm that the Llama model is available. Keep Manager open. Paste the prompt into Codex.

```text
Use only the Pachyderm MCP tools for this test. Check pachyderm_state,
pachyderm_list_agents and pachyderm_list_workflows. Stop if the worker or
Llama 3.1 8B is offline. If sales-judge or sales-review already exists, show
me its definition and stop so we do not overwrite earlier work.

Create sales-judge of kind reviewer with approval enabled, a 256-token
budget and the instruction "Check the statistics against the report.
Give the count, mean, min and max for amount and flag any discrepancy."
Deploy revision 1 and poll until deployed. Show me the pipeline name.

Save a workflow named sales-review with these steps and dependencies.
input uses record and has no parents.
profile uses profile, stats uses statistics, and checks uses quality.
Each of these three steps needs input.
summary uses report and needs profile, stats and checks.
review uses sales-judge and needs summary and stats.

Use conversation cluster-test and request ID turn-1. Run sales-review on
[{"region":"west","amount":10},{"region":"east","amount":30},{"region":"east","amount":20}]
Give me the run ID and Console link as soon as it starts. Poll the run,
report step transitions and stop at awaiting_approval. Leave approval to me.
```

Inspect the first five results under **Approvals**, then choose **Approve step**. Ask Codex to inspect the same run, fetch `pachyderm_outputs`, and compare the review with the verified statistics. In a follow-up message, use the same conversation, a fresh request ID such as `turn-2` and omit the workflow and steps to reuse the latest DAG. Reuse an existing request ID only for an identical delivery. If Llama is unavailable, use the five-step data example until the model is installed.

## 10. Restart, diagnose and recover

For a later session on the target Mac, use the same checkout and private configuration. Start Docker Desktop first. Do not rerun provisioning after a restart.

```bash
cd "$HOME/pam-pilot/agent-manager"
export RUNTIME="$PWD/.runtime"
export KUBECONFIG="$RUNTIME/kube/config"
export PATH="$RUNTIME/bin:$PATH"
unset PAM_MANAGER_PORT
./pam local start
./pam local status
./pamcodex
```

After all runs have settled, `./pam local stop` stops only the supervised host processes. It leaves the release, pipelines, runs and PVCs intact. Keep the cluster and credentials together in your recovery plan. The Manager is a single writer with one database volume and no automatic backup. A Git archive cannot restore its state.

| Symptom | What to check |
| --- | --- |
| Pending pods or image errors | Use `kubectl --context docker-desktop -n pam-e237-pilot get pods,pvc -o wide` and inspect events for the affected pod. Confirm `desktop-worker`, dynamic storage, capacity, image architectures and the node's containerd cache. |
| Setup refuses the target | Verify the cluster identity, chart version, listener ownership and root directory permissions. Preserve any partial installation. Do not rename a production context or remove checks to force a match. |
| Registration succeeded but Console creation failed | Inspect the deployment, services, ConfigMap names and mounted Dex config name. With the intended OAuth configuration already switched, repair the missing resources before continuing. Do not blindly repeat registration. The fork's `--restore-dex` mode is for an operator returning the expected `pam-console-dex` mount to `pam-dex` after retiring Console. |
| Sign-in screen keeps returning | Use `http://localhost:4000/manager/`, check Dex and pachd readiness, then select **Sign in again** or **Switch Console account** for an expired or different session. Check the reviewer's `pam-chat` grant. Use **Reconnect** after a transient outage. |
| Runs wait or stall | Check the broker, model availability and **Approvals**. Inspect private logs in `.runtime/services` and `.runtime/logs/gateway-vm` locally. Use **Activity** and inspect the exact job and commits before retrying an unknown outcome. |
| Certificate or publisher expiry | Manager client certificates last 30 days. With no active submissions, use `python3 -B -S ops/platform-install.py --rotate` from the manager root and restart the worker and clients. Rotation does not renew the 720-hour project writer or the 90-day Dex certificate. Arrange separate credential renewal or plan a fresh disposable pilot before expiry. |
| Manager PVC exists but local profile is missing | Recover the matching private profile from your protected backup. Do not initialize a new password over an existing database or transplant another cluster's profile. |

For routine operations see [Agent Manager](agent-platform.md). [Native authentication](native-auth.md) explains the issuer, alternate operator forwards and trust recovery. Its historical example project IDs belong to the original pilot.

## What changes on another Kubernetes platform

Treat the following as engineering work before targeting shared infrastructure. The current installation is a single-project pilot. It has no tested generic Kubernetes installation mode.

| Dependency | Required adaptation |
| --- | --- |
| Cluster selection | Parameterize the pinned endpoint, context, deployment identity, namespace, release, DNS and node checks in `native_setup`, `PilotCluster`, `platform_local` and the CLI tunnels. Validate the target explicitly before making changes. Keep the existing checks for the local profile. |
| Storage and workers | Use the destination's supported Pachyderm storage backend, database and PVC classes. Replace the local hostPath and `desktop-worker` selectors in Helm, `chat_bridge.worker_spec` and the Manager pod. Test PPS placement and provenance on multiple nodes. |
| Images | Build for the node architectures, including Linux pachctl and matching Python driver wheels. Publish approved immutable image digests to a reachable registry. Replace the Docker Desktop `ctr` import and `Never` pull policy. |
| Console and identity | Integrate the target issuer, trusted CA, TLS origin, callback, grants and secrets. Update the hard-coded localhost origins, Envoy upstreams, project, reviewer and robot mapping. Avoid activating auth again on an existing installation. |
| Sandbox and boundaries | Provide a qualified OpenShell worker host and isolated broker connection. Validate access between PPS, Manager, Console and the worker. Keep admin credentials and kubeconfig away from guests. The Mac gateway is separate from Kubernetes. |
| Acceptance | Use disposable test inputs. Verify sign-in and denial, agent creation, a gated run, commit readback, replay, restart recovery and a tested backup restore before considering real data. |

The released chart, generated manifests and local tests can be checked offline. A successful installation on a new host still requires the live sign-in, VM, commit and follow-up checks above.
