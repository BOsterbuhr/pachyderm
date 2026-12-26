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

## Next gate

1. Build B06–B07 against isolated authenticated infrastructure. Deny foreign project, sibling PFS and S3 access and revoked observers, including direct API paths.
2. Replace the copy in B18 with a worker sending a prebound request to a private registration endpoint. A retry must return the original reservation. Pachyderm can retry a job despite a one-try datum setting. Inspect `src/server/worker/pipeline/transform/registry.go` in the upstream checkout.
3. For B19, check the independent receipt against the dispatch, job, counts, version, provenance and output. Release exactly one broker attempt through a conditional database transaction. Verify duplicate and lost acknowledgements with a failing worker.
4. For B21–B22, connect one host-approved model. Vary quota without announcing the expected result. Require valid delegation, pinning, reviewer access and an unaffected ordinary pipeline. Keep the higher-risk gateway off.
5. For M06, time twenty blinded source-identification cases against the existing logs. Track correctness and false confirmations before evaluating the proposed 50 percent reduction in median time. No user study has run.
