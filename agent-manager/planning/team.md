# Implementation handoff

The lead scheduled work in waves with a maximum of four concurrent agents including the lead. Related profiles shared assignments. The 37 profiles describe responsibilities across this build. The six nodes in the recorded customer scenario are separate scripted agents. Ticket details and original release criteria remain in [backlog.csv](backlog.csv).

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

## Next gate

1. Exercise the [restore procedure](../ops/restore.md) in a separately isolated deployment. Restarting a retained PVC does not establish an independent backup. Keep the first interrupted native run on hold. A pachd environment change caused a PPS worker to expect a missing Secret before a claim. The successful run mounted only the issuer certificate in pachd.
2. Verify the issuer lifecycle, metadata visibility and mutation boundary. Preserve the trust mount through upgrades. Keep user and robot credentials outside the model. Existing `repoReader` permissions include pipeline-reader administration.
3. Exercise live cancellation and orphan reconciliation. The direct macOS microVM driver and the same-node network policy test cover different boundaries. Qualify controller isolation and an unaffected ordinary pipeline before model testing.
4. Use an approved model for the shortfall and sufficient quota cases. Distinguish a genuine pass from a scripted decision. Remain read-only through B22.
5. Collect the blinded human results and qualify the full matrix before considering a staging canary. Keep all external writes disabled. Production requires independent evidence and a separate decision.
