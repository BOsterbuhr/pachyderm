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

## Next gate

1. B06 pins one retained SQLite ledger on one node. Test distributed ownership and stale-volume recovery separately. B07 still requires an authenticated Pachyderm environment. Deny foreign projects, sibling PFS and S3 access and revoked observers through direct API paths.
2. B18 now has a separate registration transform and a cluster-only endpoint with pinned mutual TLS. Keep the original copy pilot as a regression control. Exercise rotation and revocation with authenticated project principals.
3. B19 now checks the receipt and native provenance before creating one SQL delivery. The B21 step claims the precise reservation and delivery in one transaction. The retained ledger survived replacement. Test cancellation and orphan reconciliation. A missing sandbox result after a consumed claim must remain on hold.
4. For B21–B22, connect one host-approved model. Vary quota without announcing the expected result. Require valid delegation, pinning, reviewer access and an unaffected ordinary pipeline. Keep the higher-risk gateway off.
5. For M06, time twenty blinded source-identification cases against the existing logs. Track correctness and false confirmations before evaluating the proposed 50 percent reduction in median time. No user study has run.
