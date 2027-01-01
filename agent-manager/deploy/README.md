# Deploy Agent Manager on an existing Kubernetes cluster

[Configure a remote model in Console](../ops/model-chat.md) and follow its native conversation pipelines under **Agent Manager → Model chat**.

Use a Linux admin host and Helm 3. The release runs the Manager, PostgreSQL, a worker and a same-origin Console gateway in Kubernetes. The MCP client runs on your workstation or a trusted client host. You can close the client while an accepted run continues. There is no Mac, Docker Desktop, host Docker socket or local VM dependency.

| Starting point | First step |
| --- | --- |
| Kubernetes without Pachyderm | Follow the [optional first install of Pachyderm and Console](pachyderm/README.md). It uses a separate pinned upstream Helm release with S3, OIDC and TLS prerequisites. Then return here with its shell variables. |
| Authenticated Pachyderm 2.12.2 and working Console | Start below. The Manager chart never installs, reconfigures or activates auth on your existing Pachyderm release. |
| Existing Mac pilot | Keep its installer and credentials separate. Use a new project, database and identities here. This guide starts with empty history. |

## Open the release bundle

If you have the combined Linux release, run these commands in a fresh directory on the Linux host. Use the same extracted directory for the optional Pachyderm install and the Manager installation. If working from Git, start in the Agent Manager checkout instead.

```bash
tar -xf agent-manager-0.1.0-linux.tar
cd agent-manager-0.1.0-linux
sha256sum -c SHA256SUMS
tar -xzf agent-manager-source-0.1.0.tar.gz
cd agent-manager
```

## 1. Prepare the target

Start with a **dedicated test project and synthetic data**. This version has one trusted Console reviewer and one shared MCP identity per release. Agents use one native Pachyderm pipeline per deployed revision. Each step gets a new restricted, offline Kubernetes Job for the built-in operation. You can select a sandboxed RuntimeClass provided by your cluster. Ordinary Jobs share the host kernel. This deployment does not run OpenShell VMs or arbitrary model-written shell scripts.

The Manager records the conversation graph, approvals, attempts and verification in PostgreSQL. The graph in **Agent Manager → Runs** shows the dependencies between agents. The native Console graph shows input repos and pipelines. Each pipeline saves `output.txt`, `agent.json` and `digest.txt` to its output commit. The Manager checks the job, input lineage, pipeline revision and output before dispatching dependent work. Project readers can see the shared data. The graph covers work sent through Manager tools. Other client activity remains outside the graph.

Required capabilities include the following.

- Linux nodes, Kubernetes 1.25+ for this chart, a working cluster DNS service, and a CNI that **enforces** ingress and egress NetworkPolicies. Check the requirements and architectures of your existing Pachyderm, PPS and auxiliary images independently. The Manager image supports Linux amd64 and arm64. The archive includes only the Manager and worker image. Pull or mirror the other components separately.
- Permission to manage the release namespace and a separate empty sandbox namespace, including namespaced RBAC and NetworkPolicies. No cluster-wide role is installed by the Manager. Exclude these workloads from automatic sidecar or credential injection.
- A dynamic ReadWriteOnce StorageClass with `fsGroup` support, or a suitable existing volume. The default Manager PVC is 2 GiB. The example uses UID 1000 for the Manager and 999 for the PostgreSQL 16 container. The Manager and worker run as single replicas. This setup has no automated failover.
- Private connectivity from the Manager to pachd, from PPS workers to the Manager, from the gateway to the existing Console proxy, and from the worker to the Kubernetes API. Permit DNS and any configured HTTPS inference service for the worker. Protect internal traffic on a trusted network. The example uses internal plaintext gRPC and HTTP. Never expose the Manager's internal ports via public ingress.
- Bash, Helm 3, kubectl, Python 3.11+, OpenSSL with `-addext`, jq, curl and pachctl 2.12.2. Use Skopeo to copy the supplied image or Podman to build on Linux. Codex CLI is optional.

Use the Agent Manager directory as your working directory. In the fork, run `cd agent-manager`. The source bundle contains the chart, setup utilities, client and image sources. Never transfer a pilot's `.runtime` directory.

For an **existing Pachyderm** installation, replace the example values in this block. Use a separate authenticated operator profile for the intended cluster. If you just completed the optional first install, keep its six variables and **skip this block**.

```bash
set -euo pipefail
umask 077
export CONTEXT=your-kubernetes-context
export PACH_NS=data
export ORIGIN=https://pach.example.org
unset PACH_CONTEXT PACH_ENTERPRISE_CONTEXT PACHD_ADDRESS PACH_TOKEN
export PACH_CONFIG="$HOME/.pach/target-operator.json"
export PRIVATE
PRIVATE=$(mktemp -d "$HOME/pam-install.XXXXXXXX")
DEPLOYMENT_ID=$(pachctl inspect cluster --raw | jq -er '.deployment_id | select(length > 0)')
export DEPLOYMENT_ID
```

In either case, replace the reviewer and registry. Use the exact reviewer username from Pachyderm. Scope the administrator profile to this operator shell. `kubectl --context` and `PACH_CONFIG` select targets independently.

```bash
set -euo pipefail
umask 077
NS=pam-system
GUESTS=pam-sandboxes
RELEASE=pam-manager
PROJECT=pam-chat
REVIEWER=user:reviewer@example.org
REGISTRY=registry.example.org
REPO="$REGISTRY/team/agent-manager"
TAG=0.1.0
DOMAIN=cluster.local
ADDRESS="grpc://pachd.$PACH_NS.svc.$DOMAIN:30650"
UPSTREAM="http://pachyderm-proxy.$PACH_NS.svc.$DOMAIN:80"
HOST="$RELEASE.$NS.svc.$DOMAIN"
CHART=deploy/helm/agent-manager
VALUES="$PRIVATE/manager-values.json"
K=(kubectl --context "$CONTEXT")
H=(helm --kube-context "$CONTEXT" --namespace "$NS")
"${K[@]}" cluster-info
"${K[@]}" get nodes -L kubernetes.io/arch
"${K[@]}" get storageclass
"${K[@]}" -n "$PACH_NS" get svc
pachctl version
pachctl auth whoami
pachctl inspect cluster --raw | jq -e --arg id "$DEPLOYMENT_ID" \
  '.deployment_id == $id and (.paused != true) and (.pending_restart != true)'
pachctl list project
```

Confirm the operator profile, deployment ID, server version, service names, ports and cluster DNS suffix against your target. Adjust `ADDRESS` or `UPSTREAM` for custom services. Use the actual browser origin, HTTPS without a trailing slash or default port. Choose an unused project of up to 17 lowercase letters, digits and internal hyphens so the longest generated pipeline name fits. Do not use an existing project with other writers.

## 2. Put the Manager image in your registry

For the [expanded Manager tools](../ops/mcp-native.md) and active context checks, use the **build on Linux** instructions with this checkout and a fresh tag. The original 0.1.0 image archive predates these changes.

Choose one method. Authenticate to a registry your nodes can reach. Always publish a new tag for a changed build and pin the resulting digest.

**Copy the supplied multi-architecture archive** while inside the extracted Agent Manager directory. The image archive is one directory above it.

```bash
skopeo login "$REGISTRY"
skopeo copy --all oci-archive:../agent-manager-linux-0.1.0.oci.tar \
  "docker://$REPO:$TAG"
DIGEST=$(skopeo inspect --format '{{.Digest}}' "docker://$REPO:$TAG")
```

**Or build on Linux** for a single matching node architecture. Use a clean extracted source bundle or stage the committed files below from a Git checkout. Omit the `git archive` block for an extracted bundle and set `BUILD=$PWD`. On mixed-architecture clusters use the supplied multi-architecture image or a CI builder targeting both platforms.

```bash
BUILD=$(mktemp -d)
git archive HEAD \
  harness/pach_harness deploy/Dockerfile deploy/Dockerfile.dockerignore \
  deploy/requirements.txt deploy/install_cli.py | tar -x -C "$BUILD"
```

```bash
podman login "$REGISTRY"
podman build --file "$BUILD/deploy/Dockerfile" --tag "$REPO:$TAG" "$BUILD"
podman push --digestfile "$PRIVATE/manager.digest" "$REPO:$TAG"
DIGEST=$(cat "$PRIVATE/manager.digest")
```

The build checks the Linux pachctl archive and Python wheel hashes. It requires access to the base image registry, GitHub release assets and PyPI. The PostgreSQL and gateway images are separate. PPS and the guests use pinned Python images. Mirror those images and set `postgres.image`, `gateway.image`, `pps.image` and `sandbox.image` when necessary. Keep the verified Python interpreter path and use digests for the PPS and sandbox images.

## 3. Provision identities and namespaces once

Use empty, dedicated namespaces. The sandbox policy selects **every Pod** in the guest namespace. Never select a shared or system namespace. Disable service mesh injection there. Keep users and unrelated workloads out. Test actual CNI enforcement with disposable Pods before sending data. The worker checks for all-Pod deny rules and rejects additional allow policies, but the API cannot establish whether the CNI enforces those rules.

```bash
"${K[@]}" create namespace "$NS"
"${K[@]}" create namespace "$GUESTS"
"${K[@]}" label namespace "$GUESTS" pod-security.kubernetes.io/enforce=restricted
pachctl create project "$PROJECT"
ROBOT="pam-writer-$(openssl rand -hex 6)"
printf '%s\n' "$ROBOT" > "$PRIVATE/robot-name"
pachctl auth set project "$PROJECT" projectViewer,repoReader "$REVIEWER"
pachctl auth set project "$PROJECT" projectWriter "robot:$ROBOT"
pachctl auth get project "$PROJECT"
pachctl auth get-robot-token "$ROBOT" --ttl 720h --quiet > "$PRIVATE/publisher.token"
```

Verify the writer has exactly `projectWriter` on this project. The Console account needs a direct `projectViewer` grant and `repoReader` for artifact links. It controls the Manager, including approvals. Do not treat the account as a read-only observer. Keep other writers and cross-project grants out of this test.

Generate three different identities. For a TLS-enabled pachd endpoint use `grpcs://` in `ADDRESS` and add `--server-ca /path/to/public-ca.pem` if using a private CA. The server certificate covers the Manager's cluster DNS name and the loopback tunnel. The utility refuses overwrites and discards the temporary signing key.

```bash
IDENTITIES="$PRIVATE/identities"
python3 -B -S deploy/credentials.py \
  --out "$IDENTITIES" --manager-host "$HOST" --address "$ADDRESS" \
  --deployment-id "$DEPLOYMENT_ID" --project "$PROJECT" \
  --token-file "$PRIVATE/publisher.token" --client-port 18082
"${K[@]}" -n "$NS" create secret generic pam-manager --from-file="$IDENTITIES/manager"
"${K[@]}" -n "$NS" create secret generic pam-worker --from-file="$IDENTITIES/worker"
```

| Identity | Location and access |
| --- | --- |
| Manager | The Manager Secret contains the project writer profile, database password, server certificate and client pins. Only the database password is projected into the PostgreSQL sidecar. |
| Worker | Worker mTLS certificate and a namespaced ServiceAccount. It can create and remove guest Jobs and input ConfigMaps, list Pods and inspect network policies. Only this worker receives the optional inference Secret. |
| Sandbox | No service account token or model key. The worker verifies the admitted Pod before releasing a Pod-bound immutable input ConfigMap. The guest returns a bounded termination message. Kubernetes administrators, audit systems and readers of these objects may see content. |
| MCP client | Give the client operator only the generated `client` directory via a protected channel, preserving its layout and file permissions. Keep the whole `PRIVATE` directory and Kubernetes credentials away from the model. |

## 4. Configure and install

Create a non-secret values file for the selected cluster. JSON is accepted by Helm. Review [values.example.yaml](values.example.yaml) and the [full defaults](helm/agent-manager/values.yaml) for additional options. The example reuses an existing HTTPS edge.

```bash
jq -n --arg domain "$DOMAIN" --arg repo "$REPO" --arg digest "$DIGEST" \
  --arg project "$PROJECT" --arg ns "$PACH_NS" --arg addr "$ADDRESS" \
  --arg id "$DEPLOYMENT_ID" --arg origin "$ORIGIN" --arg reviewer "$REVIEWER" \
  --arg proxy "$UPSTREAM" --arg guests "$GUESTS" \
  '{clusterDomain:$domain, image:{repository:$repo, digest:$digest},
    pachyderm:{address:$addr, deploymentId:$id, project:$project, namespace:$ns},
    console:{origin:$origin, reviewer:$reviewer}, gateway:{upstream:$proxy},
    sandbox:{namespace:$guests}}' > "$VALUES"
jq -e '.image.digest | test("^sha256:[0-9a-f]{64}$")' "$VALUES"
```

Review and edit `$VALUES` before installing. Decide the model name, storage, PPS image and placement now.

- **Registry access** — Add `image.pullSecrets` as an array of existing Secret names in the release namespace. `sandbox.pullSecrets` names Secrets in the guest namespace. Prefer node-based access for guests. Configure PPS pulls through Pachyderm separately.
- **Placement and storage** — Set `persistence.storageClassName` or `persistence.existingClaim`. Set `manager.nodeSelector`, `worker.nodeSelector` and `pps.nodeSelector` as needed. Use `sandbox.runtimeClassName` for a preconfigured runtime such as Kata. Verify the runtime's admission settings with the guest template.
- **Browser access** — With an existing edge, leave chart ingress disabled. For a new, dedicated HTTPS route the chart can own, configure `gateway.ingress.enabled`, `className` and `tlsSecretName` under `gateway.ingress`. The TLS Secret must exist in `$NS`. The chart uses the host from `console.origin`. Avoid two Ingresses claiming the same host and path.
- **Model access** — The five data agents work immediately without inference. Planner, analyst and reviewer use an operator-supplied HTTPS chat completions endpoint. The worker sends the authorized prompt and selected input to that service, including conversation memory and instructions when present. Check data handling and billing first. This chart does not provision GPUs, weights or provider accounts.

For example, to enable inference with a bearer token and internal CA, have a secret manager write `$PRIVATE/model-key` and `$PRIVATE/model-ca.crt`, then run the following optional block. Replace the URL and exact served model ID. Omit both the CA file option and `caKey` for a publicly trusted endpoint. The endpoint must accept `max_tokens` and non-streaming requests and return a single assistant message with a stop reason and prompt/completion token counts.

```bash
"${K[@]}" -n "$NS" create secret generic pam-inference \
  --from-file=api-key="$PRIVATE/model-key" --from-file=ca.crt="$PRIVATE/model-ca.crt"
jq '.model={name:"example-model", endpoint:"https://inference.example.org/v1/chat/completions",
            existingSecret:"pam-inference", apiKeyKey:"api-key", caKey:"ca.crt"}' \
  "$VALUES" > "$VALUES.new"
mv "$VALUES.new" "$VALUES"
```

Lint and inspect the exact manifests. The server dry run requires both namespaces and admission permissions. On a fresh install expect three Deployments, two Services, a PVC, a ConfigMap, sandbox RBAC, service accounts and two NetworkPolicies. There are no Secret values in the chart.

```bash
helm lint --strict "$CHART" -f "$VALUES"
helm template "$RELEASE" "$CHART" -n "$NS" -f "$VALUES" > "$PRIVATE/rendered.yaml"
"${K[@]}" apply --dry-run=server -f "$PRIVATE/rendered.yaml"
"${H[@]}" upgrade --install "$RELEASE" "$CHART" -f "$VALUES" --wait --timeout 10m
"${K[@]}" -n "$NS" get deploy,pods,svc,pvc
"${K[@]}" -n "$GUESTS" get networkpolicy,role,rolebinding,serviceaccount
pachctl list pipeline --project "$PROJECT"
```

You can substitute the packaged `agent-manager-0.1.0.tgz` for the chart directory. Deployment readiness confirms process connectivity. Initial agent publication continues in the background. Wait for the eight seeded revisions to reach **Deployed** before testing. Recheck the pipelines and **Agents** page if deployment takes longer than the rollout.

## 5. Connect Console and watch a run

For an existing HTTPS edge, point the **browser** route for the same Console hostname at `$RELEASE-gateway.$NS.svc.$DOMAIN:80`. Preserve the path, query, Host and Origin. Keep the original internal proxy as `gateway.upstream`. Do not point it back at the public hostname. Keep native gRPC clients on their existing pachd endpoint. The gateway serves `/manager/` and proxies Console and its identity routes. If using chart ingress, verify DNS and the TLS certificate for that route.

```bash
curl -fsS "$ORIGIN/manager/config.js"
curl -fsS "$ORIGIN/auth/config" >/dev/null
printf 'Open %s/project/%s and then %s/manager/\n' "$ORIGIN" "$PROJECT" "$ORIGIN"
```

For a test installation already configured for `http://localhost:4000` including its identity callbacks, you can instead port-forward `service/$RELEASE-gateway` on `4000:80`. `localhost` and `127.0.0.1` are different origins.

1. Sign in to Console as the configured reviewer and open the project. Use **Agent Manager** or go directly to `/manager/` on the same origin. Confirm the worker is online, the five data agents are available and the catalog has deployed. With no inference endpoint configured, select **Example · Data review** or a data agent in **New run**. The analyst requires a model. Verify a different account cannot access Manager data.
2. Under **Agents**, choose **Create agent**. Give it a distinct name such as `numbers-test`, choose the `statistics` kind, enable approval, save the draft and select **Deploy**. Wait for the revision to deploy. Confirm `agent-numbers-test-v1` appears in the project.
3. Choose **New run**, start a conversation using that agent and submit `[10,20,30]`. Review and approve the pending step in Console. In **Runs**, open the step to inspect the verified result, pipeline, Job and output commit. The mean should be 20. **Sandboxes** shows the Kubernetes receipt and disposal.
4. In another terminal, with the same context and guest namespace, watch each temporary Job appear and disappear during the next test.

```bash
kubectl --context "$CONTEXT" -n "$GUESTS" get jobs,pods --watch
```

## 6. Connect Codex and verify two turns

From an **operator** terminal on the client host, keep this private forward open. With a separate client host, arrange authenticated private forwarding to its loopback address. The browser, PPS and MCP use distinct ports. Keep `8081` internal and never send MCP traffic to the browser gateway.

```bash
kubectl --context "$CONTEXT" -n "$NS" port-forward --address=127.0.0.1 \
  "service/$RELEASE" 18082:8082
```

In a **client** shell use the source bundle and only the transferred client profile. Set `PAM_CLIENT_PROFILE` to its absolute path. Use only ASCII letters, digits, spaces, slashes, underscores, dots and hyphens in this path. If needed, update `native/platform/manager/port` inside that copy to match the local port. Run the first check for readiness, then run the second to **create a new synthetic conversation with two real turns**. Both contact the Manager and may add audit events.

```bash
unset PAM_MANAGER_PORT
export PAM_CLIENT_PROFILE="$HOME/.config/pam/client"
python3 -B -S deploy/smoke.py --runtime "$PAM_CLIENT_PROFILE"
python3 -B -S deploy/smoke.py --runtime "$PAM_CLIENT_PROFILE" --run --timeout 900
```

The smoke test uses the certificate-only Manager connection. With the current source build, expect 36 Manager tools and an online worker. The test prints the conversation and run IDs. Watch **Runs** for `record` feeding `profile`, `statistics` and `quality`, then `report` joining those branches. It checks means 20 and 30, five verified steps per turn, the same pipeline names and fresh output commits. A timeout does not cancel work. Inspect the printed run before resubmitting.

For Codex, use the current source client and Manager image. In the **client** shell, put pachctl 2.12.x on `PATH` and sign in with your own least-privileged CLI context for this cluster and project. The CLI needs a route to pachd in addition to the Manager tunnel. Keep operator and publisher credentials out of the client shell. Verify the active user and the project marked `*` before continuing.

```bash
pachctl config get active-context
pachctl auth whoami
pachctl list project
./pamcodex --manager mcp get pachyderm --json |
  jq -e '.enabled and .transport.args[:2] == ["pachctl", "--manager"]'
./pamcodex --manager
```

In Codex, enter `/mcp`. Plain `./pamcodex` runs [native `pachctl_*` tools](../ops/pachctl-mcp.md) using the CLI identity. The `--manager` option adds the 36 `pachyderm_*` tools. Before managed calls, the client checks the active CLI project and live deployment ID against the Manager. Accepted workflows run under the Manager's own project writer. No personal login token goes to the Manager.

For certificate-only access without a local CLI, a stdio MCP host can launch the absolute path to `pam` with arguments `platform`, `--runtime` and the absolute client profile. This mode exposes only the Manager tools.

To watch Codex deploy an additional agent, use this prompt with a fresh suffix each time.

> Use only the `pachyderm_*` Manager tools. Check state and list the deployed agents. Create a statistics agent named stats-demo-01, deploy it and wait for deployment. Start conversation demo-01 with [10,20,30]. Run record first, fan out to profile, stats-demo-01 and quality, then join all three in report. Print the run ID and Console URL as soon as you submit. Poll until complete, inspect verified outputs, and then send [10,20,60] to the same conversation with a fresh request ID, omitting steps so the graph is reused. Compare the means and list the two sets of pipeline names and output commits. Stop on any unconfirmed mutation and check history before trying again.

## 7. Operate and recover

| Symptom | Check |
| --- | --- |
| Pending Manager or failed database | Inspect the PVC, StorageClass, filesystem ownership, Secret keys and PostgreSQL logs. A new random password cannot open a previously initialized database. |
| Manager restarts before becoming ready | Check the publisher token lifetime, deployment ID, robot grant, DNS, pachd port and CA. Compare the journal binding before changing targets. |
| Manager target mismatch | Check `pachctl config get active-context`, the active project in `pachctl list project`, the deployment ID, the Manager client profile and the tunnel. Check that the Manager image includes the context check. |
| Worker offline | Check service DNS against the certificate SAN, the two distinct Secrets, RBAC in the guest namespace, the deny-all policy, worker DNS and Kubernetes API access. |
| Stuck on Connect to Console | Check `/manager/config.js` at the exact browser origin, issuer redirects, the browser's Console login and the direct reviewer grant. An origin mismatch or a missing `authn-token` header will prevent access. |
| Jobs never finish | Verify the PPS worker namespace and labels (`component=worker`, `pipelineProject`), DNS and TCP 8081. Check guest image pulls, admission mutations, RuntimeClass and volume mounts. A guest may briefly wait for its input while the worker validates the Pod. |
| Model unavailable or a step waits | Test a data-only run first. Check endpoint name, URL, certificate, key, rate limits and response format. Configuration readiness alone does not confirm a successful inference. |
| Unknown or interrupted result | Inspect the original attempt, Sandbox receipt, PPS Job and commit. Use recovery for eligible stored results. Never blindly replay an uncertain write. |

Use the operator shell for diagnostics. Avoid sharing raw logs, object dumps, pod termination messages or credentials.

```bash
"${H[@]}" status "$RELEASE"
"${K[@]}" -n "$NS" logs "deployment/$RELEASE" -c manager --tail=50
"${K[@]}" -n "$NS" logs "deployment/$RELEASE" -c postgres --tail=50
"${K[@]}" -n "$NS" logs "deployment/$RELEASE-worker" --tail=50
"${K[@]}" -n "$GUESTS" get jobs,pods,events
```

**Before changes**, drain active work, back up PostgreSQL and the matching Manager Secret, and preserve the operator config, values, Pachyderm metadata and object storage. Rehearse restoration separately. The journal pins the deployment ID, project, writer identity, callback hostname, PPS image and placement, driver and model ID. Use a fresh project and database for a different binding. Keep the same release, namespace and DNS suffix for recovery. Treat pipeline definitions as immutable. Review transform changes before upgrading.

**Rotate before expiry.** The example robot token lasts 720 hours and the certificates default to 90 days. Mint a new token for the same saved robot. Run `credentials.py` with a new output directory, the original target and `--database-password-file "$IDENTITIES/manager/password"`. Create two new versioned Secrets, change `manager.existingSecret` and `worker.existingSecret` together, rerun the Helm upgrade and replace the client profile. Restart the private forward. Verify access before retiring old credentials. With unchanged Secret names, explicitly restart the affected Deployments after changing Secret contents.

**Uninstall only after draining.** Move the external browser route back to the original Console proxy first. Run `helm --kube-context "$CONTEXT" -n "$NS" uninstall "$RELEASE"` only for the Manager release. The chart retains the Manager PVC and sandbox deny policy. Separately provisioned Secrets, namespaces, the Pachyderm release, project, pipelines and commits remain. Before reinstalling, inspect retained resources and use `persistence.existingClaim` for the original PVC. Keep the deny policy in force while any guest remains.

## Offline checks

From a full checkout with Helm 3 and either PyYAML or Python yq with jq, run the following checks. The optional bootstrap tests require the checksum-verified upstream chart described in its guide.

```bash
helm lint --strict deploy/helm/agent-manager -f deploy/values.example.yaml
python3 -B -W error -m unittest discover -s deploy/tests
(cd harness && python3 -B -S -W error -m unittest discover -s tests)
PACHYDERM_CHART=/path/to/pachyderm-2.12.2.tgz python3 -B deploy/pachyderm/test_bootstrap.py
```

These checks exercise configuration, certificate separation, Helm templates and simulated operations. Complete the live sign-in, admission, network isolation, two-turn test, restart and recovery checks on your own target before relying on it for real data.
