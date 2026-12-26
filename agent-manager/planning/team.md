# Implementation handoff

The lead scheduled work in waves with a maximum of four concurrent agents including the lead. Related profiles shared assignments. The 37 profiles describe responsibilities across this build. The six nodes in the recorded customer scenario are separate scripted agents. Ticket details and original release criteria remain in [backlog.csv](backlog.csv).

## Integrated local services

| Work | Owner and verification | Unresolved dependency |
| --- | --- | --- |
| [Identity](../ops/issuer-probe.md) and [rotation](../ops/dex-rotation.md) | Lead and harness engineer checked two native identities and an isolated Dex rollover. | On-cluster rotation, raw metadata and narrower permissions remain open. |
| [State](../ops/manager-db.md) and [registration](../ops/registration-bridge.md) | The PFS engineer built the single-writer bridge and the lead tested it with a real database. Reconnects with a wrong run, request or digest queued nothing. | Real worker cutover and independent storage recovery. |
| [Tools](../ops/tool-service.md) and [events](../ops/event-ingest.md) | Harness and backend engineers checked lost replies, independent file rollback and event gaps. The simulated tree reconstructs accepted turns locally at restart. | Native host and live authenticated producers. |
| [PPS history](../ops/revision-probe.md) | The PPS engineer built the upgrade check. The lead verified two native revisions, a stopped pipeline and exact readback. | In-flight upgrades and changes to executable code. |
| [Reviewer](../ops/view-service.md) | Console engineering and the lead tested search, agent selection, cursor reads and revocation. Product reviewed evidence boundaries. | Deployed integration, independent reviewers and the blinded study. |

## Team responsibilities

| Profile | Deliverable or review question | Tickets |
| --- | --- | --- |
| architect | Keep the host outside untrusted execution and identify service boundaries. | B01, B34 |
| backend_engineer | Persist and resolve one simulated approval without replaying unknown outcomes. | B23–26 |
| infrastructure_engineer | Keep the local release independent of existing cloud contexts. | B01 |
| qa_engineer | Exercise retries, expired leases and independent recovery on four Python versions. | B10, B29 |
| documentation_engineer | Check integrated commands, expected results and partial readback. | B14, B28 |
| reviewer | Find inconsistencies in receipt ordering, isolation and the viewer. | B12, B19, B28 |
| pachd_engineer | Identify the authenticated dispatch boundary missing from the packet copy. | B18 |
| protocol_engineer | Distinguish a stable call ID from the identity of a delivery attempt. | B05, M01 |
| state_engineer | Persist intents, leases and uncertain outcomes before allowing replay. | B06 |
| pjs_engineer | Determine whether retries could duplicate reservation or release. | B18, B19 |
| pfs_engineer | Verify repo, path, commit, manifest and exact bytes for each report. | B11, B17 |
| storage_engineer | Bound archive size and check inventory before reconstruction. | B27 |
| data_access_engineer | Exercise sibling denial at the host and identify the remaining S3 test. | M03 |
| recovery_engineer | Separate offline reconstruction from a database and chunk restore. | B02, B28 |
| pps_engineer | Check version, effective defaults, provenance, datum counts and output. | B16, B19, M04 |
| worker_engineer | Distinguish task execution from an idempotent worker reservation. | B18 |
| identity_engineer | Check who proposes, who approves and which scope applies in the simulation. | B07, B23 |
| routing_engineer | Restrict tool discovery to the host-selected scope. | M01 |
| cli_engineer | Export live and local schemas without opening a store. | B14, M07 |
| python_engineer | Validate the Python tool envelope, scopes and native handles. | M01 |
| console_engineer | Display every recorded turn, receipt and pinned file in the offline viewer. | B13, M05 |
| integrations_engineer | Define what an external host must send to expose delegation. | M07 |
| kubernetes_engineer | Verify namespaced chart resources, local storage placement and networking. | B01, B20 |
| observability_engineer | Keep reported readiness separate from independent write evidence. | B15, B26 |
| release_engineer | Pin release tools and document the gap from the upstream checkout. | B01 |
| metadata_engineer | Link each actor to its input, job and output receipt. | B12, M05 |
| openshell_engineer | Require the correct gateway/driver pair and verify disposal before dispatch. | B04, B20, B21 |
| agent_control_engineer | Scope actor turns and persistent calls to the assigned run. | B08, M02 |
| action_engineer | Simulate one conditional write with explicit approval and suspension. | B23–26 |
| evidence_engineer | Sign a bounded public projection and reject inconsistent records. | B27, B28 |
| harness_engineer | Test the first-party loop with a deterministic model and offline transports. | B09, B10 |
| product_market | Define a blinded comparison with the customer's current review process. | M06 |
| product_platform | Specify the next case pair with opposite quota decisions and a real model. | B09, B22 |
| product_assurance | Require independent custody before representing the package as audit evidence. | B27, B28 |
| product_design | Show the human reviewer decisions, source versions and cleanup without controls. | M05 |
| product_delivery | Hold customer release until identity, access denials and reviewer permissions pass. | B22 |
| product_challenge | Check whether the receipts actually establish an external effect. | B15, B28 |

## Dispatch recovery and identity assignments

The table identifies the agent responsible for each assignment and the additional profiles grouped with that agent. The lead integrated the work, tested the pilot and prepared the synthetic readbacks. The PPS specialist also took a separate implementation assignment. See [the recovery procedure](../ops/recovery.md) and [release criteria](isolation-gates.md).

| Assigned agent | Other profiles in the assignment | Work |
| --- | --- | --- |
| state_engineer | storage_engineer, metadata_engineer, recovery_engineer | B06 and B21. Verify the ledger ID and writer generation and preserve immutable completions. |
| identity_engineer | routing_engineer, protocol_engineer, backend_engineer | B07, B06 and B21. Match mTLS pins to the role, URI and scope on every request. Restrict completion to managers. |
| kubernetes_engineer | infrastructure_engineer, release_engineer, pjs_engineer | B06. Retain the volume, protect resource cleanup by UID and observe policy changes. |
| pachd_engineer | pfs_engineer, pps_engineer, data_access_engineer | B07. Refuse inactive native auth, check scoped grants and redact diagnostic errors. |
| pps_engineer | — | B19. Recheck native evidence after process loss without starting another pipeline. |
| harness_engineer | openshell_engineer, worker_engineer, agent_control_engineer, action_engineer | B21. Store the broker receipt before completion. Reconcile without repeating execution. |
| console_engineer | cli_engineer, integrations_engineer, python_engineer, observability_engineer | B13 and B14. Require explicit scope for inspection. Distinguish uncertain work from a recorded result. |
| qa_engineer | evidence_engineer | B10. Exercise isolation, fencing, lost replies and missing records using local TLS and SQLite. |
| product_delivery | product_assurance, product_challenge, product_design, product_market, product_platform | B29. Set gates for independent review, recovery and direct access denials. |
| documentation_engineer | — | B06 and B19. Document run, restore, resume, hold and pause operations. |
| reviewer | architect | Read-only review. Identified an argument disclosure and a missing release receipt after response loss. |

## Native pilot assignments

Profiles shared work in waves under the four-session limit. Each writer committed their own changes with a ticket and agent trailer. The lead handled the operator credentials, live operations, integration, evidence and publication. Architecture and independent code review were read-only.

| Assignment | Additional profiles | Deliverable |
| --- | --- | --- |
| architect | — | Trace authority and ownership across worker, host and storage boundaries. |
| identity_engineer | protocol_engineer, routing_engineer | Check issuer, audience, principal mapping and revocation. Complete direct local Dex login. |
| pachd_engineer | backend_engineer, python_engineer | Bind the robot transport to its deployment and project. Guard first activation and persist recovery material before changing the cluster. |
| pfs_engineer | pps_engineer, data_access_engineer | Verify pinned commits and native denials over PFS and S3. Add the [independent restore verifier](../ops/restore.md). |
| state_engineer | storage_engineer, agent_control_engineer, recovery_engineer | Fence leases, enforce a shared budget and cancel turns. Exercise [stale and mixed backups](../ops/restore-check.md). |
| openshell_engineer | worker_engineer, pjs_engineer, harness_engineer | Account for each sandbox attempt, including cancellation, unknown results and disposal. |
| console_engineer | cli_engineer, metadata_engineer, observability_engineer | Pin observer identity and scope on reads. Resume versioned changes and export HTML. |
| kubernetes_engineer | release_engineer, infrastructure_engineer | Measure network policy, inventory exposure and [report release prerequisites](../ops/production-decision.md). |
| integrations_engineer | python_engineer, protocol_engineer | Exercise the host bridge and a [second runtime](../ops/second-runtime.md) with two quota outcomes. |
| qa_engineer | evidence_engineer, action_engineer | Add qualification controls for cancellation, restart, denial, failed PPS and late replies. Compare [hypothetical policy changes](../ops/policy-compare.md) offline. |
| action_engineer | — | Verify a [simulated conditional scale request](../ops/stage-gateway.md) without network access. |
| metadata_engineer | identity_engineer | Rebuild the [tenant revision index](../ops/impact.md) and route local withdrawal notices. |
| product_delivery | product_market, product_platform, product_assurance, product_design, product_challenge | Prepare the [20-case comparison](blind-review.md). Separate human results from synthetic examples. |
| documentation_engineer | — | Document [native access](../ops/native-auth.md), cleanup and recovery procedures. |
| reviewer | — | Check failure handling and recheck explicit denial evidence, worker cleanup, S3 preflight, execution mode and snapshot digests. |

## Local validation and service implementation

The next waves kept four concurrent slots, including the lead. The lead ran the local cluster, VM, isolated database and recovery drills. Each contributor committed their code, fixtures or guidance separately. Related roles shared a worktree in sequence. Direct access to operator credentials remained with the lead.

| Responsibility | Contribution |
| --- | --- |
| Release, storage and recovery | [Compare the two source revisions](../ops/baseline.md) and [restore PFS files](../ops/restore.md) in a network-disabled container. |
| Identity and data access | [Verify 36 native file denials](../ops/observer-access.md) and [six write denials](../ops/observer-mutation.md). Keep metadata visibility separate from access to bytes. |
| Protocol, QA and backend | Freeze the [v1 contract](../ops/envelopes.md), exercise [one offline scenario](../harness/tests/test_manager_scenario.py), and [reassemble events](../ops/event-ingest.md) against a trusted manifest. |
| State, agent control and CLI | Rehearse [PostgreSQL](../ops/manager-db.md), enforce [local delegated controls](../ops/run-control.md), and exercise the [mTLS client and listener](../ops/companion.md) across restarts. The stores remain separate. |
| Harness, OpenShell and PPS | Validate [individual host proposals](../ops/host-step.md), reconcile a [cancelled VM](../ops/cancellation.md) and [verify stopped jobs](../ops/host-readback.md). |
| PFS and Console | Compare an [ordinary pipeline](../ops/coexist.md) against a separate review. Read two [host checkpoints](../ops/native-auth.md#inspect-the-completed-host-cases) with different users. |
| Product delivery and assurance | Separate operator observations from [independent review](model-review.md) and the [blinded study](blind-review.md). |

## Local engineering results

- The state and control engineers joined the companion and native worker for [one PostgreSQL dispatch](../ops/postgres-pilot.md). The retained SQLite installation was left in place.
- Console, backend, identity and harness engineering verified [the embedded browser review](../ops/embedded-review.md). The lead deployed the Console, tested certificate renewal and revoked the fresh test session. The PFS change is opt-in and has not been installed on the pilot server.
- The OpenShell engineer supplied the [Go client](../core/openshell/README.md). The lead checked a VM and both [Astra decisions](model-review.md). A separate reviewer inspected the deployment.
- Observability, action, evidence and QA engineering tested signed [response windows](../ops/target-audit.md), [settlement](../ops/action-recovery.md) and [custody](../ops/custody.md). Metadata and integrations added [durable withdrawals](../ops/impact.md) and [explicit MCP calls](../ops/mcp-adapter.md). Those tests used local fixtures.

## Worker recovery and access checks

- Control engineering added [leased turns](../ops/turn-lease.md). PPS review identified delayed lock acquisition and missing grants. The follow-up tests both cases. A coordinated rollback of the whole SQLite database still requires independent reconciliation.
- PFS and PPS engineering built the [child ledger](../ops/child-handles.md) and [job binding](../ops/handle-job.md). The lead tested the host and a separate recovery process on the native pilot. Recovery verifies a trusted roster digest before resolving a handle. A preflight failure leaves the path available for a first admission. An uncertain write must never be repeated.
- The lead verified [role withdrawal](../ops/embedded-review.md) at the deployed API on a dedicated sample and restored the original role. Read-only browser testing during withdrawal remains open. Reviewers flagged the boundary between the companion simulation, the trusted host and a deployed actor tree. Test that boundary next.

## Restricted reader and report checks

- Identity engineering added a repository-only role in the development fork. Data access engineering selected it explicitly in the [parent read and recovery checks](../ops/child-handles.md#require-the-restricted-parent-role). It can read repository history. Keep the single-owner repositories and path, commit and digest checks. No production scope or per-path server authorization follows from this role.
- The lead ran both [observer](../ops/observer-access.md) and [Console](../ops/embedded-review.md) checks. The unchanged pilot accepts the original scopes. In strict mode it disclosed the project to the peer. Role discovery rejected the new mode before provisioning. Product assurance and PPS review flagged the previous dependence on visible peer metadata and the project RPC error wrapper. Preserve explicit denials in both layers.
- PFS engineering limited child reports to [approved measurements](../ops/report-policy.md). The lead upgraded disposable copies of three synthetic version 1 ledgers. Each retained both verified reports, all original manifest and receipt rows and its 103-byte charge. The three source files kept their original hashes and versions. These are compatibility checks on controlled samples. They do not establish independent custody or general content safety.

## Native handler and worker isolation trials

- Identity and data access engineering tested direct and inherited repository access, explicit metadata denials, signed S3 version reads and revocation. The lead ran both tests with [separate disposable databases](../ops/isolated-auth.md). QA flagged accidental local execution. The identity engineer added a second isolation check before database setup. The fork handler results are independent of the installed 2.12.2 observations.
- Kubernetes engineering added checks for both worker placements, image pins, admitted pod lifetimes and probe handlers. The lead repeated the [cross-node experiment](../ops/network-isolation.md) after the admission checks were tightened. Both runs cleaned up. Product assurance retained the hold because the tested pods cannot establish guest isolation or gateway readiness.

## Console replay and restricted metadata

- Console engineering added authenticated cursor replay and selected-agent reasons. QA checked reconstruction and found a same-session rollback after retry and a refresh deadline issue. The follow-up tests cover both fixes. The lead checked exact sequence numbers and each agent’s links in [isolated Chromium](../ops/embedded-review.md#repeat-the-component-check). Product assurance kept native role withdrawal in a running browser separate from temporary proxy denial.
- PFS and PPS engineering aligned named pipeline and spec metadata permissions in the restricted fork. The lead verified that an open subscription withheld the next revision after grant removal. A separate writer proved the S3 operations worked on the same mutable path that denied writes to the reader. See the [isolated results](../ops/isolated-auth.md).
- Harness engineering added a [signed read check](../ops/observer-access.md#qualify-generic-s3-object-denials) for generic S3 denials. Run it on a qualified fork deployment. The installed pilot still uses the older gateway. No live grant, deployment, staging or production change was part of these trials.

## Fork packaging and observer checks

- Release engineering and the lead reproduced [the ARM64 smoke image and matching CLI](../ops/baseline.md) on one workstation. QA checked both CLI copies against a synthetic loopback service. The image lacks PostgreSQL 17 recovery clients. Keep deployment on hold until the complete build and rollback are verified.
- PFS and harness engineering added [the restricted write trial](../ops/observer-mutation.md#restricted-fork-mode). The lead verified [isolated native denials](../ops/isolated-auth.md) for repository creation, PFS writes and signed S3 PUTs by a viewer and an unassigned peer. A separate writer changed the object and the response identified the resulting commit.
- Product reviewed the evidence boundaries. The stock pilot blocked the [paired read check](../ops/observer-access.md#qualify-generic-s3-object-denials) at the version gate. The restricted read and write checks still need live Dex sessions on a qualified fork deployment. B01 and B07 remain live partial.

## Metadata checks across projects

- PFS, PPS and harness engineering covered branch inspection, spec file reads, mixed commit sets and hidden jobs. A viewer can inspect an authorized pipeline while a mixed set remains unavailable without access to its ordinary commits. The lead verified that one hidden job did not displace the authorized result from a one-item job list.
- The [four isolated tests](../ops/isolated-auth.md) passed at `23ebd2e584d4`. They include grant withdrawal during a wait and a separate compatibility check with restrictions disabled. The lead checked S3 responses and rebuilt the [image and CLI](../ops/baseline.md) at the same revision. The read-only check on the stock pilot stopped at the version gate.
- Product retained the live deployment and recovery gates. Qualify cross-project workflows, long transfers, already issued file set handles, graph links and large inventories separately. Deployment, staging and production remain on hold.

## Suspending a run tree

- State engineering and QA reproduced both orders of a worker start racing with a hold on the manager database. A worker exited after its start committed. A new controller kept the attempt visible through expiry and resume without invoking another callback.
- Action engineering tested a [six-run gateway simulation](../ops/suspension.md). The lead checked manager and project boundaries, stale approval epochs and release IDs. The [recorded run](../evidence/subtree-suspension.json) used separate PostgreSQL and SQLite exercises on one host.
- B24 remains offline partial. Bind an independently verified approval to a stable target effect and coordinate suspension across hosts before considering any action pilot.

## Signed approval and recovery

- Identity engineering verified the exact typed request and active roles with disposable keys. State engineering and QA tested a single slot across projects, approval expiry during a lease, rollback and fresh approval after revocation. The lead ran the [combined trial](../ops/signed-scale.md) with separate connections on one PostgreSQL host.
- The simulated gateway received one conditional patch. After a lost reply and a lost database acknowledgement, another controller recovered the original delivery as unknown. A replacement call from either project was refused. The [test record](../evidence/signed-scale.json) does not establish a target write count.
- Product review kept B23, B24 and B26 offline partial and B25 blocked. Independent signer custody, live roles, recovery across hosts and reconciliation against independent target evidence remain open.

## Reviewing an uncertain delivery

- State and evidence engineering added a [separate PostgreSQL auditor](../ops/scale-settlement.md) for the synthetic shop case. QA tested the login boundaries, required approval coordinates and two transactions that rolled back. The lead recovered a committed observation after a lost reply and verified the original delivery history stayed intact.
- The [signed exercise](../evidence/scale-settlement.json) returned unknown for a current export with a coverage gap. Distinct valid observations produced permanent conflict. No evidence reopened the delivery.
- B26 remains offline partial. The trial used one host and one process controlled all three disposable keys. Independent custody, current export pins, target counts, readiness and multi-host recovery remain separate gates.

## Next gate

1. Extend the [simulated admission and review scenario](../ops/controlled-steps.md#run-the-six-agent-check) from the one-task native trial to a complete actor tree with multi-host lease recovery. Preserve pending or unknown states on lost replies. Test recovery of independent watermarks and non-PFS state. Keep the first interrupted native run on hold. A pachd environment change caused a PPS worker to expect a missing Secret before claim. The successful run mounted only the issuer certificate in pachd.
2. Close metadata visibility and repoReader administration gaps. Rehearse signing key and certificate rollover. Preserve the issuer trust mount through upgrades. Keep native credentials outside the model.
3. Test the Kubernetes sandbox controller and gateway with actual sandbox workloads on separate workers. Repeat the ordinary pipeline comparison with a separate owner. The macOS VM and host-initiated control establish narrower results.
4. Obtain independently attributable model records for both quota outcomes. Keep external actions disabled. A reported PASS alone cannot authorize a change.
5. Collect the blinded results and qualify the full matrix before considering a staging canary. Production needs independent evidence and a separate decision.
