# Console on the local Docker Desktop pilot

Open [Console](http://localhost:4000) or [Agent Review](http://localhost:4000/project/pam-tree-59958b9891/agent-review). Keep the hostname `localhost` for Dex. Use `reviewer@pam.local` and the password in the private runtime's `native/oidc/reviewer.json`. To copy just the password on the Mac, run the following from the fork root. Clear the clipboard after signing in.

```sh
export RUNTIME="$(cd ../agent-manager/.runtime && pwd -P)"
jq -j .password "$RUNTIME/native/oidc/reviewer.json" | pbcopy
```

The local pilot is a separate deployment alongside the 2.12.2 Helm release. It does not modify pachd, native roles or the chart. The chart's Console and proxy must be off. All services are ClusterIP. Never expose these HTTP endpoints on a LAN or the internet. This single-operator setup assumes trusted cluster peers. No registry upload is required.

## Reconnect

After restarting Docker Desktop, replacing the pod or renewing credentials, start a new forward if port 4000 is free. Leave the terminal open. Keep the original pachd and Dex forwards for command-line tests. A Dex pod replacement ends the old Dex forward on its next connection.

```sh
kubectl --context docker-desktop -n pam-e237-pilot port-forward --address localhost service/pachyderm-proxy 4000:8080
```

Expect HTTP 200 from `/health` and `/auth/config`. A browser login should open the project and show six agents, 26 events, three jobs and six file references. The other test account cannot open this review. A short session may require sign-in again. The selected review is an isolated copy of a stopped synthetic run. Each poll checks the current native session, project and repository permissions. Other projects have no embedded review in this installation. The server keeps its original metadata visibility. The default chart settings and the fork's optional PFS filter are unchanged.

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
