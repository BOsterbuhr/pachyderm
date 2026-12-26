# Deployment and request routing

Verified at `e237475e9910a2d6299d7d2c3d6fc3b9a8f28f0b`.

## Establish the deployment profile

Start with the [chart values](../../../../etc/helm/pachyderm/values.yaml#L7) and the release overrides. The [storage helper](../../../../etc/helm/pachyderm/templates/_helpers.tpl#L7) requires a deployment target. With `deployTarget=LOCAL`, pachd mounts a [node-local hostPath](../../../../etc/helm/pachyderm/templates/pachd/deployment.yaml#L554). The [local-dev example](../../../../etc/helm/examples/local-dev-values.yaml#L21) instead points at an existing MinIO endpoint. For non-LOCAL targets, check the [required storage URL](../../../../etc/helm/pachyderm/templates/pachd/deployment.yaml#L53) before investigating object access.

Both profiles render Deployments for pachd, pachw, Console, PgBouncer and the Envoy proxy. PostgreSQL, etcd and Loki run as StatefulSets, with Promtail as a DaemonSet. The [etcd template](../../../../etc/helm/pachyderm/templates/etcd/statefulset.yaml#L5) requires a positive replica count. The [subchart conditions](../../../../etc/helm/pachyderm/Chart.yaml#L57) independently gate PostgreSQL and Loki. If either is external, verify [PgBouncer’s upstream host](../../../../etc/helm/pachyderm/templates/pgbouncer/deployment.yaml#L43) or [Loki logging and endpoint settings](../../../../etc/helm/pachyderm/values.yaml#L840). [Determined](../../../../etc/helm/pachyderm/values.yaml#L64) and [Cloud SQL Auth Proxy](../../../../etc/helm/pachyderm/values.yaml#L1224) are opt-in.

## Trace a failed request

1. Check exposure first. The [proxy Service](../../../../etc/helm/pachyderm/values.yaml#L1368) defaults to ClusterIP on port 80, targeting [8080](../../../../etc/helm/pachyderm/templates/proxy/deployment.yaml#L87). [Ingress](../../../../etc/helm/pachyderm/values.yaml#L621) and the [separate gRPC/S3 load balancer](../../../../etc/helm/pachyderm/values.yaml#L876) default off. Enabling [proxy TLS](../../../../etc/generate-envoy-config/envoy-tls.jsonnet#L6) redirects HTTP to HTTPS and serves traffic on 8443 behind service port 443.
2. Check [Envoy route order](../../../../etc/generate-envoy-config/envoy.jsonnet#L6). gRPC and [AWS authorization headers](../../../../etc/generate-envoy-config/pachyderm-services.libsonnet#L40) select the API and S3 gateway. The [path rules](../../../../etc/generate-envoy-config/pachyderm-services.libsonnet#L68) send `/dex`, the OIDC callback, `/archive/`, `/jsonschema/`, `/pfs` and `/api/` to pachd. Remaining traffic reaches Console. Metrics use a separate port. Edit Jsonnet and [regenerate Envoy configuration](../../../../etc/helm/pachyderm/BUILD.bazel#L9) for route changes.
3. If the UI loads but queries fail, follow [Console’s backend address](../../../../etc/helm/pachyderm/templates/console/deployment.yaml#L88) through [namespace DNS](../../../../etc/helm/pachyderm/templates/_helpers.tpl#L123) to [pachd-peer port 30653](../../../../etc/helm/pachyderm/templates/pachd/peer-service.yaml#L16), then [container port 1653](../../../../etc/helm/pachyderm/templates/pachd/deployment.yaml#L454). Check pachd readiness separately from proxy health.

The [startup, readiness and liveness probes](../../../../etc/helm/pachyderm/templates/pachd/deployment.yaml#L469) all execute `/pachd --readiness` with independent timing settings. If pachd repeatedly restarts during startup, compare the probe thresholds with the time spent [waiting for PostgreSQL and applying migrations](../../../../src/internal/pachd/builder.go#L148). A healthy [Envoy admin endpoint](../../../../etc/helm/pachyderm/templates/proxy/deployment.yaml#L107) alone cannot establish that pachd is serving requests.

## Diagnose missing workers

Zero [pachw replicas at installation](../../../../etc/helm/pachyderm/templates/pachw/deployment.yaml#L16) is expected. The [controller](../../../../src/server/pachw/server/pachw.go#L56) scales this Deployment from storage, URL and preprocessing task counts, subject to [replica limits](../../../../etc/helm/pachyderm/values.yaml#L793).

PPS creates [pipeline ReplicationControllers and headless Services](../../../../src/server/pps/server/worker_rc.go#L1068) at runtime. For missing resources, check [pachd RBAC](../../../../etc/helm/pachyderm/templates/pachd/rbac/role.yaml#L26). For pending pods, inspect [tolerations, node selectors, priority and resource requests](../../../../src/server/pps/server/worker_rc.go#L508). For crashes, distinguish the [init container, user image running the worker and pachd storage sidecar](../../../../src/server/pps/server/worker_rc.go#L447).

## Reproduce offline

From the repository root with Helm 3 and bundled chart dependencies, run each check separately. Suppress rendered manifests because they contain Secrets.

```sh
helm lint etc/helm/pachyderm --strict --set deployTarget=LOCAL
helm template pachyderm etc/helm/pachyderm --set deployTarget=LOCAL >/dev/null
helm template pachyderm etc/helm/pachyderm -f etc/helm/examples/local-dev-values.yaml >/dev/null
```

These checks cover chart validation and rendering. They cannot verify scheduling, connectivity or persisted data. For changes, select [Helm assertions](../../../../etc/helm/test/BUILD.bazel#L3) and [manifest schema tests](../../../../etc/helm/BUILD.bazel#L28) matching the affected profile. Preserve existing PVCs and selectors during upgrades.
