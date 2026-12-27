# Optional first install of Pachyderm and Console

Skip this guide if you have authenticated Pachyderm with a working Console. Continue with the [Agent Manager chart](../README.md). These commands install a **separate upstream Pachyderm 2.12.2 release** in a new namespace on an existing Linux Kubernetes cluster. No Docker daemon or desktop cluster is involved.

The example is for a small, trusted pilot with synthetic data. It uses upstream Console, embedded Dex with your OIDC provider, AWS S3, and one instance each of etcd and PostgreSQL. This is a single point of failure for each datastore. Review support for the pinned images, including PostgreSQL 13.3.0, your licensing requirements, backups, resource limits and upgrade plan before using production data. Budget for nodes, persistent disks, S3 storage and requests, network transfers, and any paid DNS, TLS, ingress or identity services. The example does not provision those services.

## 1. Prepare the target

Use a trusted Linux administration host with Bash, kubectl, Helm 3 (tested with 3.17.3), Python 3.10+, curl, jq, OpenSSL, sha256sum and pachctl 2.12.2. The Linux CLI release names and checksums for amd64 and arm64 are in [install_cli.py](../install_cli.py). Confirm the node architectures and registry access for **all** upstream images separately. The chart uses Kubernetes DNS, a default dynamic ReadWriteOnce StorageClass and two 10 GiB test claims. Size disks for your IOPS and retention needs. Choose a cluster where admission policies allow the upstream workloads, including PPS workers. Allow only trusted operators to create workloads and access Secrets in the Pachyderm namespace.

Arrange these inputs before installation.

* Create an empty, private S3 bucket exclusively for this cluster. The S3 identity needs bucket listing and location access, object read, write and delete operations, and multipart uploads including list and abort. Check bucket ownership, uploader ACL and encryption key requirements. Prepare a dedicated access key ID and secret in separate private files with no trailing newline. This example uses static credentials and requires planned rotation. Short-lived credentials need a refresh mechanism.
* Reserve one DNS hostname and a trusted HTTPS certificate for Console and Agent Manager. For the initial test, route that host at your site's TLS gateway to `pachyderm-proxy.data.svc.cluster.local:80`, preserving the path, query, original Host and HTTPS scheme. Allow access only to test users. Verify the host is reachable wherever OIDC requires it. The upstream release exposes ClusterIP services only. Its internal HTTP and gRPC traffic requires a trusted, isolated network.
* Register a confidential web client with your existing OIDC provider. Allow the exact redirect `https://pach.example.org/dex/callback` using your real hostname. The provider must supply a verified email for the future reviewer. Restrict app access to the intended identities. Dex issues tokens under `/dex`. The chart configures its own clients for `/authorization-code/callback` and `/oauth/callback/?inline=true`.
* Have your secret manager write a private YAML file containing the **list** below, substituting all four placeholders. The issuer is the provider's exact discovery issuer. Use quoted strings for the client credentials. Keep this file outside the checkout, with mode 0600.

```yaml
- id: organization
  type: oidc
  name: Organization
  config:
    issuer: "<provider-issuer-https-url>"
    clientID: "<registered-client-id>"
    clientSecret: "<registered-client-secret>"
    redirectURI: "https://<console-host>/dex/callback"
    scopes: [openid, profile, email]
```

## 2. Pin and check the chart

Start a fresh Bash shell in the Agent Manager repository root. Substitute your context, hostname and three input file paths. Keep shell tracing off. Use a protected home directory outside source control.

```bash
set -euo pipefail
umask 077
export CONTEXT=your-kubernetes-context
export PACH_NS=data
export ORIGIN=https://pach.example.org
AWS_ID_FILE=/secure/path/to/access-key-id
AWS_SECRET_FILE=/secure/path/to/secret-access-key
CONNECTOR=/secure/path/to/oidc-connectors.yaml
test -s "$AWS_ID_FILE"
test -s "$AWS_SECRET_FILE"
test -s "$CONNECTOR"
kubectl --context "$CONTEXT" cluster-info
kubectl --context "$CONTEXT" get storageclass
PRIVATE=$(mktemp -d "$HOME/pach-bootstrap.XXXXXXXX")
export PRIVATE
export PACHYDERM_CHART="$PRIVATE/pachyderm-2.12.2.tgz"
curl -fsSL -o "$PACHYDERM_CHART" \
  https://github.com/pachyderm/helmchart/releases/download/pachyderm-2.12.2/pachyderm-2.12.2.tgz
echo "71d594560ef16cf839dcd2852342c752a006b06a98fef56c27fd785e19caf9e9  $PACHYDERM_CHART" | sha256sum -c -
cp deploy/pachyderm/values.yaml "$PRIVATE/pachyderm-values.yaml"
DEPLOYMENT_ID=$(openssl rand -hex 16)
export DEPLOYMENT_ID
printf '%s\n' "$DEPLOYMENT_ID" > "$PRIVATE/deployment-id"
```

Edit `$PRIVATE/pachyderm-values.yaml` to set `proxy.host` to your hostname without a scheme or path, `pachd.storage.amazon.region` to your bucket region, and **both** bucket fields to the same bucket, retaining the `s3://` prefix on `storageURL`. Keep credentials out of Helm values, command arguments and debug output. Save the deployment ID with your recovery material. Always pass the same ID on upgrades.

Upstream 2.12.2 creates a fixed `pachyderm-storage-secret` from values. [external_storage.py](external_storage.py) extracts its non-credential settings and removes just that object from Helm's manifest. This allows Kubernetes to supply credentials independently. The filter requires the exact pinned template and rejects nonempty S3 credential fields. Use this post-renderer for **every** install and upgrade. Keep the separately managed Secret in sync with storage configuration.

```bash
FILTER="$PWD/deploy/pachyderm/external_storage.py"
test -x "$FILTER"
opts=(-n "$PACH_NS" -f "$PRIVATE/pachyderm-values.yaml" --set-string "pachd.clusterDeploymentID=$DEPLOYMENT_ID")
helm lint "$PACHYDERM_CHART" --strict "${opts[@]}"
helm template pachyderm "$PACHYDERM_CHART" "${opts[@]}" |
  "$FILTER" --storage-files "$PRIVATE/storage"
helm template pachyderm "$PACHYDERM_CHART" "${opts[@]}" --post-renderer "$FILTER" >/dev/null
```

For a repeatable offline test of the shipped sample with the same archive, install PyYAML or Python yq with jq and run `python3 -B deploy/pachyderm/test_bootstrap.py -v` with `PACHYDERM_CHART` exported. This checks lint, the real Helm post-renderer, Secret references, OIDC URLs, service visibility and claims. It cannot establish registry access, storage permissions, login, or cluster readiness.

## 3. Create the namespace and private credentials once

Confirm the cluster and namespace are the intended new installation. Stop if the namespace exists. These commands create external Secrets from files. Keep the generated files in secure recovery storage and protect the Kubernetes Secret store. Do not pass bootstrap material to models, workers, or Agent Manager.

```bash
kubectl --context "$CONTEXT" create namespace "$PACH_NS"
k=(kubectl --context "$CONTEXT" -n "$PACH_NS")
openssl rand -hex 16 | tr -d '\n' > "$PRIVATE/root-token"
for key in db-user db-admin api-oauth console-oauth; do
  openssl rand -hex 32 | tr -d '\n' > "$PRIVATE/$key"
done
"${k[@]}" create secret generic pach-root --from-file=root-token="$PRIVATE/root-token"
"${k[@]}" create secret generic pach-database \
  --from-file=postgresql-password="$PRIVATE/db-user" \
  --from-file=postgresql-postgres-password="$PRIVATE/db-admin"
"${k[@]}" create secret generic pach-api-oauth \
  --from-file=pachd-oauth-client-secret="$PRIVATE/api-oauth"
"${k[@]}" create secret generic pach-console-oauth \
  --from-file=OAUTH_CLIENT_SECRET="$PRIVATE/console-oauth"
"${k[@]}" create secret generic pach-upstream --from-file=upstream-idps="$CONNECTOR"
"${k[@]}" create secret generic pachyderm-storage-secret \
  --from-file="$PRIVATE/storage" \
  --from-file=AMAZON_ID="$AWS_ID_FILE" --from-file=AWS_ACCESS_KEY_ID="$AWS_ID_FILE" \
  --from-file=AMAZON_SECRET="$AWS_SECRET_FILE" --from-file=AWS_SECRET_ACCESS_KEY="$AWS_SECRET_FILE"
```

## 4. Install and test

```bash
helm install pachyderm "$PACHYDERM_CHART" --kube-context "$CONTEXT" \
  "${opts[@]}" --post-renderer "$FILTER" --wait --timeout 15m --hide-notes
"${k[@]}" get pods,pvc,svc
curl -fsS "$ORIGIN/dex/.well-known/openid-configuration" |
  jq -e --arg issuer "$ORIGIN/dex" '.issuer == $issuer'
```

Confirm both claims are bound and the Console, proxy and pachd deployments are ready. If installation fails, inspect pod events, required Secret **names and keys**, storage provisioning, image pulls and issuer connectivity. Preserve the original ID, credentials, namespace, volumes and S3 data when repairing a partial installation. Rotating external Secrets requires the affected processes to reload them. Database password changes also require coordinated database updates.

In another terminal, set the same `CONTEXT` and `PACH_NS`, then run the following forward. Wait for it to bind to loopback and leave it open during setup. If binding fails, stop and resolve the conflict before using the root profile.

```bash
kubectl --context "$CONTEXT" -n "$PACH_NS" port-forward --address 127.0.0.1 svc/pachd 30650:30650
```

Back in the initial shell, use a new operator-only profile. The release already activates native auth. Never run a second activation against this cluster.

```bash
unset PACH_CONTEXT PACH_ENTERPRISE_CONTEXT PACHD_ADDRESS PACH_TOKEN
export PACH_CONFIG="$PRIVATE/bootstrap.json"
python3 - <<'PY'
import json, os, pathlib
context = dict(pachd_address="grpc://127.0.0.1:30650",
               cluster_deployment_id=os.environ["DEPLOYMENT_ID"],
               session_token=(pathlib.Path(os.environ["PRIVATE"]) / "root-token").read_text())
with open(os.environ["PACH_CONFIG"], "x") as file:
    json.dump(dict(v2=dict(active_context="bootstrap", metrics=False,
                           contexts=dict(bootstrap=context))), file)
PY
pachctl inspect cluster --raw | jq -e --arg id "$DEPLOYMENT_ID" '.deployment_id == $id'
pachctl auth whoami
pachctl auth get cluster
pachctl auth get project default
```

Expect `true` and `pach:root`. Review the initial grants. **Only on this empty, dedicated installation**, if `allClusterUsers` holds the default `projectCreator` cluster and `projectWriter` default project grants, remove those grants before opening access. If the bindings differ, investigate before changing them.

```bash
pachctl auth set cluster none allClusterUsers
pachctl auth set project default none allClusterUsers
pachctl auth get cluster
pachctl auth get project default
```

Sign into `$ORIGIN` through your organization's identity provider. The reviewer may have no projects yet. Continue with the [Agent Manager project and writer setup](../README.md) in this shell. Retain the current `PACH_CONFIG`, `PRIVATE`, `CONTEXT`, `PACH_NS`, `DEPLOYMENT_ID` and `ORIGIN`. Use `grpc://pachd.data.svc.cluster.local:30650` inside this trusted cluster and `http://pachyderm-proxy.data.svc.cluster.local:80` as the Agent Manager gateway upstream. Adjust the DNS suffix for your site. When the gateway is ready, move the HTTPS route to that gateway while keeping the hostname and callbacks unchanged. Use one owner for that route to avoid conflicting Ingress rules. Close the port-forward after setup and restrict the bootstrap profile to administrative recovery.
