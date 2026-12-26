# B25 · Conditional staging scale exercise

**Deployment stays blocked.** [simulate_scale](../harness/pach_harness/stage_gateway.py)
has no network client, destination credential, CLI, Console control or model tool.
Only the offline tests inject a trusted in-memory transport. The callback runs
in the host process. Never give it a real client or credentials.

Run the [gateway tests](../harness/tests/test_stage_gateway.py) from the repository root.

```sh
cd harness
python3 -B -S -W error -m unittest discover -s tests -p test_stage_gateway.py -v
```

The [six-run suspension exercise](suspension.md#local-gateway-exercise) also
checks descendant holds and prevents a second dispatch after a missing reply.

The [signed PostgreSQL trial](signed-scale.md) also verifies cross-project
exclusion, approval expiry and recovery after a lost commit acknowledgement.
It runs with its own database and an in-memory route.

## What the fixture enforces

1. Only the `shop` tenant and `fixture` issuer are eligible. A missing route,
   a cluster other than `stage-01`, redirects or retry counts other than integer
   zero for both client and mesh stop dispatch before consumption.
2. [SimulatedGrants.dispatch](../harness/pach_harness/grants.py) checks the
   writer and current authority, expiry, approved digest and entire typed
   CHG-1842 request. Substituting production revokes the approval. A corrected
   proposal requires a new call and independent approval. Suspension invalidates
   unused grants even if the run later resumes.
3. The ledger consumes one approval and commits its attempt ID with state
   `unknown` before calling the transport. The sole request uses
   `PATCH /apis/apps/v1/namespaces/shop/deployments/cart/scale` with
   `application/json-patch+json`. It tests UID `U1`, resourceVersion `R1`
   and desired replicas `3` before replacing only `/spec/replicas` with `5`.
   These checks belong to one [conditional patch](https://kubernetes.io/docs/reference/using-api/api-concepts/#updates-to-existing-resources)
   on the [Deployment scale subresource](https://kubernetes.io/docs/reference/kubernetes-api/apps/deployment-v1/).
4. The gateway never follows a redirect, refreshes a version or retries. A
   transport reply, including HTTP 200, leaves the attempt unknown. Preserve
   the original ledger and attempt. Do not resend after a crash or timeout.
   A competing approval cannot dispatch while an earlier attempt is unknown
   or applied. One-time consumption allows a crash before the send, so the
   target may have received zero requests.

## What still blocks a staging exercise

The route settings describe a simulation. A separate qualification must prove
the actual cluster identity, a single writer with `patch` restricted to
`apps/deployments/scale` for `shop/cart`, and no alternate agent credentials.
Disable retries, hedging and redirects across the client, proxies and mesh.
Measure independent destination request counts during concurrent deliveries,
lost replies, redirects, contention and rate limiting. Exercise real scale
preconditions on a disposable target only after authorization.

The attempt ID is local. Independent evidence must match the destination's
request identity, actor, target and exact operation. Keep readiness separate.
The fixture auditor can resolve only synthetic statuses 200, 409 and 429. The
test transport uses 422 to illustrate a failed precondition. It stays on hold,
as does every ambiguous or missing record. Distributed fencing, audit ingestion,
ledger restoration and a live rollout decision remain open.
