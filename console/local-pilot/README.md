# Console on the local Docker Desktop pilot

## Fresh Console for Agent Manager

Follow the [separate-cluster walkthrough](../../agent-manager/ops/separate-cluster.md) for the full installation. This path runs Console and Envoy without the historical review database, review relay or Studio. The Manager image still uses `pam-console-relay:pilot-1` as its build base. The older procedures below apply to installations with an archived review.

Run these commands once from the fork root after activating native authentication, configuring Dex and importing `pam-console:agents-live-1` and `envoyproxy/envoy:v1.32.6` on `desktop-worker`. Keep the private pachd forward active. Point `RUNTIME` at the new pilot's private runtime.

```sh
export KUBECONFIG="$RUNTIME/kube/config"
kubectl kustomize console/local-pilot
kubectl --context docker-desktop -n pam-e237-pilot create --dry-run=server -k console/local-pilot
python3 -B -S console/local-pilot/prepare.py --runtime "$RUNTIME" --manager-only
kubectl --context docker-desktop -n pam-e237-pilot create -k console/local-pilot
kubectl --context docker-desktop -n pam-e237-pilot rollout status deployment/console
```

Preparation checks the cluster pin and issuer, registers the Console OAuth client and restarts Dex. Restart any Dex CLI forward afterward. Expect two ready containers. Continue with the Manager installer to add the `/manager/` route. If preparation stops partway, inspect the existing objects and Dex mount before recovery. The `--renew` flag is only for historical relay certificates. The `--restore-dex` flag restores the original provider after removing Console.

## Existing review pilot

Open [Agents](http://localhost:4000/project/pam-agents/agents) to create and run agents. See the [quick start](../../agent-manager/ops/console-agents.md) for a sample. For the original pilot, open [Console](http://localhost:4000) or [Agent Review](http://localhost:4000/project/pam-tree-59958b9891/agent-review). Keep the hostname `localhost` for Dex. Use `reviewer@pam.local` and the password in the private runtime's `native/oidc/reviewer.json`. To copy just the password on the Mac, run the following from the fork root. Clear the clipboard after signing in.

```sh
export RUNTIME="$(cd ../agent-manager/.runtime && pwd -P)"
jq -j .password "$RUNTIME/native/oidc/reviewer.json" | pbcopy
```

Console runs alongside the 2.12.2 Helm release. The optional Agents setup adds a project, repository roles and a publisher. It leaves the existing review and Helm release intact. The chart's Console and proxy must be off. All services are ClusterIP. Never expose these HTTP endpoints on a LAN or the internet. This single-operator setup assumes trusted cluster peers. No registry upload is required.

## Reconnect

After restarting Docker Desktop, replacing the pod or renewing credentials, start a new forward if port 4000 is free. Leave the terminal open. Keep the original pachd and Dex forwards for command-line tests. A Dex pod replacement ends the old Dex forward on its next connection.

```sh
kubectl --context docker-desktop -n pam-e237-pilot port-forward --address localhost service/pachyderm-proxy 4000:8080
```

Expect HTTP 200 from `/health` and `/auth/config`. Opening the Agent Review link after login should show six agents, 26 events, three jobs and six file references. The other test account cannot open this review. A short session may require sign-in again. The selected review is an isolated copy of a stopped synthetic run. Each poll checks the current native session, project and repository permissions. Other projects have no embedded review in this installation. The server keeps its original metadata visibility. The default chart settings and the fork's optional PFS filter are unchanged.

## Fresh install from the fork root

Use the prepared private runtime, Docker Desktop ARM64 worker, release, six-agent checkpoint and [native authentication](../../agent-manager/ops/native-auth.md). Verify the currently selected cluster and release. Keep the CLI's pachd forward to 127.0.0.1 on port 30650 active. Run from a clean source tree. The Docker build uses the locked frontend and backend npm inputs and two generated source directories.

```sh
set -eu
umask 077
export RUNTIME="$(cd ../agent-manager/.runtime && pwd -P)"
kubectl --context docker-desktop -n pam-e237-pilot get deployments,services
helm --kube-context docker-desktop -n pam-e237-pilot status pam-e237-pilot
docker --context desktop-linux buildx build --builder desktop-linux --load --platform linux/arm64 \
  --build-context protos=src/typescript --build-context schemas=src/internal/jsonschema/pps_v2 \
  -f console/local-pilot/Dockerfile -t pam-console:pilot-f6898c61-2 console
work=$(mktemp -d)
curl -fLsS https://github.com/pachyderm/pachyderm/releases/download/v2.12.2/pachctl_2.12.2_linux_arm64.tar.gz -o "$work/cli.tar.gz"
mkdir "$work/pach_harness"
cp agent-manager/harness/pach_harness/*.py "$work/pach_harness/"
docker --context desktop-linux buildx build --builder desktop-linux --load --platform linux/arm64 \
  -f console/local-pilot/Relay.Dockerfile -t pam-console-relay:pilot-1 "$work"
docker --context desktop-linux pull --platform linux/arm64 envoyproxy/envoy@sha256:16a413173825f480637655f46ddb8ad241482b3dd0e633b20eedf6a9afbb6f0d
docker --context desktop-linux tag envoyproxy/envoy@sha256:16a413173825f480637655f46ddb8ad241482b3dd0e633b20eedf6a9afbb6f0d envoyproxy/envoy:v1.32.6
docker --context desktop-linux save pam-console:pilot-f6898c61-2 pam-console-relay:pilot-1 envoyproxy/envoy:v1.32.6 | \
  docker --context desktop-linux exec -i desktop-worker ctr -n k8s.io images import --platform linux/arm64 -
kubectl --context docker-desktop -n pam-e237-pilot create --dry-run=server -f console/local-pilot/pilot.yaml
python3 -B -S console/local-pilot/prepare.py --runtime "$RUNTIME"
kubectl --context docker-desktop -n pam-e237-pilot create -f console/local-pilot/pilot.yaml
kubectl --context docker-desktop -n pam-e237-pilot rollout status deployment/console
```

Preparation verifies the release and original immutable Dex configuration. It adds a dedicated authorization-code client to a new Secret, preserves the original client and switches the Dex config mount. This briefly restarts Dex on its existing database. The relay receives no operator profile, session, Kubernetes credentials or CA signing key. It uses a private scratch volume and a loopback channel to pachd. Backend and relay keys use separate immutable Secrets.

## Renew or recover

The dedicated client and relay TLS chain lasts 30 days. Client readiness checks a verified TLS connection. Rotate from the operator host with the same runtime and a working pachd forward. This reloads the six-agent checkpoint and project policy, rolls both endpoint certificates together and removes the old Secrets after a successful rollout. It leaves the Dex client and native grants unchanged. Restart the port-forward after the rollout. Do not reapply the original manifest over a rotated deployment.

```sh
python3 -B -S console/local-pilot/prepare.py --runtime "$RUNTIME" --renew
```

For a failed rotation, inspect the rollout and the Secret names in the active and previous ReplicaSets. Both generations remain available if the rollout failed before cleanup. Revert to the previous ReplicaSet only if its Secrets still exist and have valid certificates. Remove only verified unused generations. A completed rotation requires a fresh rotation rather than an undo to discarded credentials.

For a partial install or removal, inspect the exact objects and mounted provider first.

```sh
kubectl --context docker-desktop -n pam-e237-pilot get deployments,services,secrets,configmaps -l pam=local-console
kubectl --context docker-desktop -n pam-e237-pilot get deployment pam-dex -o jsonpath='{.spec.template.spec.volumes[?(@.name=="config")].secret.secretName}'
```

Stop the Console forward. Remove only the matching Console deployment and the two services created by this install. If the config mount says `pam-console-dex`, run the restore command below. Skip it if it says `pam-dex`. For any other mount, stop and investigate. Confirm Dex readiness and the original mount before deleting the copied provider configuration. Delete only the reviewed names from this installation, including any suffixed client and relay Secrets from rotation. Preserve the original `pam-dex` resources, its PVC and all pachd resources.

```sh
kubectl --context docker-desktop -n pam-e237-pilot delete -f console/local-pilot/pilot.yaml --ignore-not-found
python3 -B -S console/local-pilot/prepare.py --runtime "$RUNTIME" --restore-dex
kubectl --context docker-desktop -n pam-e237-pilot rollout status deployment/pam-dex
```

If only the CLI Dex forward stopped, restore it with the following command.

```sh
kubectl --context docker-desktop -n pam-e237-pilot port-forward --address 127.0.0.1 service/pam-dex 15556:5556
```

## Add the Agents workspace

Start from a working local Console with Dex, the pinned relay image, the private runtime and pachd port forward described above. Use a clean checkout of the fork on Apple silicon. These commands run from its root. Keep private data out of the build context. The model image verifies the pinned Qwen 2.5 0.5B Instruct GGUF checksum. Only the gateway is forwarded to localhost. The model service runs on pod loopback without credential mounts.

Build the current Console and worker with fresh tags for every code change. The base relay must be available in the local Docker image store.

```sh
set -eu
umask 077
export RUNTIME="$(cd ../agent-manager/.runtime && pwd -P)"
work=$(mktemp -d)
tag="agents-$(git rev-parse --short HEAD)"
mkdir "$work/model" "$work/studio"
git archive HEAD:agent-manager/harness pach_harness | tar -x -C "$work/studio"
curl -fLsS https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf -o "$work/model/qwen.gguf"
build_local_pam_image() {
  docker --context desktop-linux buildx build --builder desktop-linux --load --platform linux/arm64 "$@"
}
build_local_pam_image -f console/local-pilot/Model.Dockerfile -t pam-studio-model:qwen25-05b "$work/model"
build_local_pam_image -f console/local-pilot/Studio.Dockerfile -t "pam-studio:$tag" "$work/studio"
build_local_pam_image --build-context protos=src/typescript --build-context schemas=src/internal/jsonschema/pps_v2 \
  -f console/local-pilot/Dockerfile -t "pam-console:$tag" console
docker --context desktop-linux save "pam-console:$tag" "pam-studio:$tag" pam-studio-model:qwen25-05b | \
  docker --context desktop-linux exec -i desktop-worker ctr -n k8s.io images import --platform linux/arm64 -
```

**Run the next command only on first installation.** It creates `pam-agents`, seeds `agent-inputs@master:/brief.txt`, creates `agent-reports` and the `agent-review` pipeline, grants the configured reviewer access, and installs a 720-hour publisher token in an immutable Secret. It refuses to overwrite the existing project or Secret. The recovery flag `--resume` is only for a verified partial installation with the original sample, grants and pipeline, before creation of the Secret. It revokes the previous publisher token. Preserve the project when upgrading.

```sh
python3 -B -S agent-manager/ops/studio-project.py --runtime "$RUNTIME"
```

Deploy after inspecting the dry run. The second invocation updates the gateway, adds a 512 MiB persistent claim and replaces the single Console pod. Wait for running work to finish before any restart. The attached volume retains agent definitions and history, including prompts and outputs. An interrupted publication requires manual reconciliation. Never run a second writer or discard the claim to fix a login or rollout problem.

```sh
rollout_pam_agents() {
  python3 -B -S console/local-pilot/agents-rollout.py --runtime "$RUNTIME" \
    --console-image "pam-console:$tag" --studio-image "pam-studio:$tag" "$@"
}
rollout_pam_agents
rollout_pam_agents --apply
kubectl --context docker-desktop -n pam-e237-pilot get pods -l app=console
```

Expect five ready containers. [Reconnect](#reconnect) and verify the sample, the historical review, and the model selection. Check that the local model is ready before starting a run. For rollback, confirm the prior revision has valid mounted Secrets and compatible state before using `kubectl --context docker-desktop -n pam-e237-pilot rollout undo deployment/console --to-revision=REVISION`. Reconnect again. Undoing a Deployment preserves the claim, project, published reports and pipeline.

GPT-6.3 Astra is optional. The pilot reads `api-key` from the optional `pam-agents-astra` Secret on startup. Use the operator's secret management channel and a funded API account. Restart Console and reconnect to load a changed key. Selecting Astra explicitly sends instructions, selected file text and any specialist notes to the API. The availability indicator checks configuration only. Check actual billing separately. Never store a key in this checkout.

The publisher token expires separately from browser sessions and relay TLS. Before expiry, pause scheduling, drain runs and rotate the dedicated robot credential through the cluster operator. Preserve its project, permissions, pipeline spec ID, Secret name, keys and labels. Restart Console and verify a new run before resuming schedules. The relay renewal command alone does not renew the publisher.

### Connect browser conversations

Use the [chat setup and isolation guide](../../agent-manager/ops/chat.md) to prepare the separate `pam-chat` project **before** the Agents rollout. This is a one-time operation. The rollout mounts only the private snapshot key in Studio. Keep the project writer profile on the operator machine. An upgrade preserves the existing Agents claim. The model and browser receive neither credential.

Start `./pam chat` from the standalone Agent Manager checkout. On the managed local model, the command opens [New chat in Console](http://localhost:4000/project/pam-chat/conversations?new). Use the reviewer account. The Mac polls Studio over the authenticated private tunnel for submit and stop requests, runs Llama 3.1 8B locally and launches a fresh offline sandbox per active step. The Console pod needs no Docker access.

In **Team** mode send a task beginning with “Run Python” to exercise all six stages. Watch the graph next to the conversation. Select an agent to open its job and the exact `output.txt` saved in its PFS output commit. Each follow-up gets a new input commit on the same DAG. Additional roles join that DAG as needed. Select **Project DAG** to see the underlying PFS and PPS resources. Stopping chat retains local history and published results. The chat writer's 720-hour token requires separate operator renewal.
