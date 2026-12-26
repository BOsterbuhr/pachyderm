# Engineering team

Use this roster from the [repository guide](../../AGENTS.md). The lead coordinates
six general engineering roles and 25 domain specialists. [Product](../product/TEAM.md)
owns customer outcomes, evidence requirements and roadmap decisions. Profiles are
available on demand. They have no independent processes, credentials or permissions.

## Dispatch

1. The lead supplies the checkout SHA, user outcome, allowed paths, constraints,
   a specific question, required checks and a stopping point. Use read-only
   investigation by default. When a named profile is unavailable, read its TOML
   and pass its instructions and task to an available general agent.
2. [Architecture](../agents/architect.toml) traces dependencies first. For a full
   review assign every specialist below a concrete behavior to verify. Queue in
   batches within available concurrency. For a focused change use relevant owners.
   No specialist delegates. Record completed and deferred reviews separately.
3. [Backend](../agents/backend_engineer.toml) and [infrastructure](../agents/infrastructure_engineer.toml)
   integrate agreed contracts and packaging when implementation is in scope.
   Assign one writer per file. Appoint one owner for each schema, generated client,
   migration and lockfile. The lead resolves interface conflicts before work resumes.
4. [QA](../agents/qa_engineer.toml) checks the combined result, including negative
   paths. [Documentation](../agents/documentation_engineer.toml) updates the operator
   path and any changed [architecture invariants](../../.agents/skills/pachyderm-architecture/SKILL.md).
   [Review](../agents/reviewer.toml) independently checks evidence against the request.
   Reproduce each material issue and retest corrections.

## Specialist ownership

Links open the profile and a starting source. Follow the full set of paths in
each profile and recheck the current branch. The last group owns proposed new
components. Its anchors identify existing integration boundaries.

### Core services and contracts

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`pachd_engineer`](../agents/pachd_engineer.toml) | Daemon and administration | [src/internal/pachd/full.go](../../src/internal/pachd/full.go) |
| [`protocol_engineer`](../agents/protocol_engineer.toml) | API contracts and code generation | [src/pfs/pfs.proto](../../src/pfs/pfs.proto) |
| [`state_engineer`](../agents/state_engineer.toml) | SQL state and transactions | [src/internal/clusterstate/current.go](../../src/internal/clusterstate/current.go) |
| [`pjs_engineer`](../agents/pjs_engineer.toml) | Queues and distributed work | [src/pjs/pjs.proto](../../src/pjs/pjs.proto) |

### Data and recovery

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`pfs_engineer`](../agents/pfs_engineer.toml) | Projects, repositories and commits | [src/client/pfs.go](../../src/client/pfs.go) |
| [`storage_engineer`](../agents/storage_engineer.toml) | Filesets, objects and collection | [src/internal/storage/server.go](../../src/internal/storage/server.go) |
| [`data_access_engineer`](../agents/data_access_engineer.toml) | Data gateways and mounts | [src/server/pfs/s3/driver.go](../../src/server/pfs/s3/driver.go) |
| [`recovery_engineer`](../agents/recovery_engineer.toml) | Snapshots and recovery | [src/internal/snapshot/recovery.go](../../src/internal/snapshot/recovery.go) |

### Execution and access

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`pps_engineer`](../agents/pps_engineer.toml) | Pipelines and job lifecycle | [src/server/pps/server/api_server.go](../../src/server/pps/server/api_server.go) |
| [`worker_engineer`](../agents/worker_engineer.toml) | Execution and datum retries | [src/server/worker/common/common.go](../../src/server/worker/common/common.go) |
| [`identity_engineer`](../agents/identity_engineer.toml) | Identity, authorization and policy | [src/server/auth/server/api_server.go](../../src/server/auth/server/api_server.go) |
| [`routing_engineer`](../agents/routing_engineer.toml) | HTTP, proxy and service discovery | [etc/generate-envoy-config/pachyderm-services.libsonnet](../../etc/generate-envoy-config/pachyderm-services.libsonnet) |

### Client applications

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`cli_engineer`](../agents/cli_engineer.toml) | Go client, pachctl and configuration | [src/client/pps.go](../../src/client/pps.go) |
| [`python_engineer`](../agents/python_engineer.toml) | Python SDK and agent instrumentation | [python-sdk/pachyderm_sdk/client.py](../../python-sdk/pachyderm_sdk/client.py) |
| [`console_engineer`](../agents/console_engineer.toml) | Console frontend and backend | [console/backend/src/index.ts](../../console/backend/src/index.ts) |
| [`integrations_engineer`](../agents/integrations_engineer.toml) | Notebooks and ecosystem adapters | [jupyter-extension/jupyterlab_pachyderm/pps_client.py](../../jupyter-extension/jupyterlab_pachyderm/pps_client.py) |

### Operations and lineage

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`kubernetes_engineer`](../agents/kubernetes_engineer.toml) | Kubernetes, Helm and worker placement | [etc/helm/pachyderm/values.yaml](../../etc/helm/pachyderm/values.yaml) |
| [`observability_engineer`](../agents/observability_engineer.toml) | Logs, metrics, tracing and debug | [src/server/logs/server/api_server.go](../../src/server/logs/server/api_server.go) |
| [`release_engineer`](../agents/release_engineer.toml) | Build, CI and distribution | [MODULE.bazel](../../MODULE.bazel) |
| [`metadata_engineer`](../agents/metadata_engineer.toml) | Labels, search and lineage indexing | [src/server/metadata/metadata.go](../../src/server/metadata/metadata.go) |

### Agent Manager services

| Specialist | Scope | Entry point |
| --- | --- | --- |
| [`openshell_engineer`](../agents/openshell_engineer.toml) | OpenShell sandbox broker | [src/server/pps/server/worker_rc.go](../../src/server/pps/server/worker_rc.go) |
| [`agent_control_engineer`](../agents/agent_control_engineer.toml) | Agent definitions, runs and delegation | [src/server/pps/server/api_server.go](../../src/server/pps/server/api_server.go) |
| [`action_engineer`](../agents/action_engineer.toml) | Approvals and external actions | [src/server/worker/pipeline/transform/worker.go](../../src/server/worker/pipeline/transform/worker.go) |
| [`evidence_engineer`](../agents/evidence_engineer.toml) | Independent archive and replay | [src/server/pfs/server/testing/server_test.go](../../src/server/pfs/server/testing/server_test.go) |

### First-party agent harness

[harness_engineer](../agents/harness_engineer.toml) owns the model loop, session
lifecycle, tool plugin contract, delegation and adapter to the manager. The local
prototype lives in [agent-manager/harness](../../agent-manager/harness/README.md).
Read the [integration guide](../../agent-manager/README.md) before using live
services. The harness has its own release cycle and build.

## Agent Manager handoff

The model operates the manager through typed, scoped calls. It chooses child
tasks, publishes files and requests approved pipelines. A trusted host binds
the caller and permissions. Human reviewers follow a read-only Console tree,
inspect public reasons and see the exact PFS revisions and PPS jobs. Keep this
tree of delegated responsibility separate from the data provenance graph.

The local `tree` command in the harness simulates these operations.
Start there before the separate single-runner approval exercise. A live pilot
must prove two siblings can publish isolated work and initiate a version-pinned
pipeline without being able to read each other's files. Verify output commit
and direct provenance, then link the validated result to the issuing agent.
Route higher-risk writes through a separate approval process.

This is a proposed implementation sequence for a disposable staging pilot.
Reconfirm decisions against the deployed release and user priorities before building.

| Work package | Lead specialist | Required input and exit condition |
| --- | --- | --- |
| 01–02 • Support and evidence | `release_engineer` | Verify pinned clients, chart and identity setup. Obtain a synthetic request, approval revision and destination audit event. Stop at observation if evidence is unavailable. |
| 03–07 • Case record | `agent_control_engineer` | Agree on versioned schemas with protocol and state. Bind parent and child scopes, ingest one runtime, and show a tenant-filtered case with missing evidence clearly marked. |
| 08 • Destination | `action_engineer` | Match an observed request to the independent target record. Separate acceptance from observed readiness. Never infer an effect from job success. |
| 09–11 • Controlled pilot | `openshell_engineer` | PFS, PPS and worker owners prove one valid dispatch receipt. Broker proves isolation and cleanup. Action owner gates one staging capability. Inject cancellation, lost replies and duplicate work. |
| 12–15 • Review | `evidence_engineer` | Verify signed evidence offline, distinguish incomplete history and validate cross-tenant denial. QA and Console own the review exercise. |
| 16–17 • Expansion | `kubernetes_engineer` | Measure an additional runtime, recovery, support cost and target restrictions. Production needs a separate decision. |

For the first runtime, `harness_engineer` owns the first-party execution loop.
`python_engineer` owns its Python client and optional framework adapters.
`agent_control_engineer` owns authoritative delegation, budgets and permissions.
`openshell_engineer` owns file transport and sandbox cleanup.
QA owns an independent scenario harness with a fake clock, model, approvals
and target. Run the same contract tests against the disposable integration.

For each cross-team handoff include the native resource identity, manager ID,
authority, expected state transitions, timeouts, idempotency key, tests and rollback.
Require an explicit owner for uncertain remote effects. Separate facts verified in
the checkout, external runtime requirements, proposed behavior and actual results.
Keep live runs and private records out of this guide.

### Worked example for future reviews

A planner delegates a staging scale request to a runner. Replace one task file
per revision, validate the job and receipt, then allocate a fresh sandbox for the
attempt. A production substitution invalidates the staging approval. A corrected
request needs fresh approval. Only the scoped gateway can write. A lost reply
leaves the action unresolved until independent target evidence arrives. Verify
history offline without contacting any tool. These are acceptance criteria.

### Handoff format

- **Owner and scope** — request, checkout SHA, assigned paths, dependent owners
- **Finding** — traced behavior, paths and symbols, evidence quality, open question
- **Change** — disposition, interface, schema compatibility, failure and recovery
- **Verification** — safe checks, exact results, omitted checks with reasons
- **Decision** — next owner, required inputs, exit criterion, rollback trigger
