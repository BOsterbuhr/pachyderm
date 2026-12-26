# Pachyderm Product team

Use this team to decide which problem warrants investment, who will use the
product and what evidence would change that decision. The lead assigns tasks
and resolves conflicts. The profiles in [agents](../agents/) run on demand.
Follow the [repository guide](../../AGENTS.md), including its dispatch fallback.

## Start a review

Example request for the project chat

> Run the Product team on the Agent Manager proposal. Recheck what changed
> since the last review, challenge the choice of Pachyderm, and return a
> ranked feature backlog, stop conditions and the smallest next experiment.

Begin with the user's decision, the exact checkout and current evidence.
Send independent questions in parallel when slots allow. If short on slots,
queue later roles and give them the relevant findings. No agent contacts
customers, authorizes infrastructure, or treats a target as an observed result.

| Role | Question | Handoff |
| --- | --- | --- |
| product_market | Who has the problem and what do they pay for now? | Current alternatives, primary sources, discovery and price tests |
| product_platform | Does this revision support the workflow? | Code anchors, reuse map, limits, smallest technical experiment |
| product_assurance | What can a reviewer conclude? | Evidence contract, retention rules and tests for unsupported claims |
| product_design | What decisions does a person make? | Storyboard, failure states and blinded reviewer tasks |
| product_delivery | What fits the budget, in which order? | Owners, dependencies, acceptance tests, gates and scope cuts |
| product_challenge | What would disprove the pitch? | Independent critique, strongest substitute and stop conditions |

The lead consolidates market, platform and assurance findings for design and
delivery. Ask the challenger to inspect the combined proposal. Report any
unresolved disagreement, revisit unsupported assumptions and record which
observations would justify the next investment. Use the engineering team for
an authorized build. Give it the specific slice, interfaces, failure cases and
acceptance tests. Revisit this brief when a product decision changes.

## Starting hypothesis for Agent Manager

The first buyer to test is a platform director whose team manages delegated
IT changes. Can the change manager reconstruct one ticket without calling the
original engineer or invoking a live tool? Begin with a single runtime, ticket
system and Kubernetes scale operation. Keep the agent runtime in place.

Use the synthetic case CHG-1842. Planner v7 delegates to Runner v4. A human
approves three to five replicas of cart in shop on stage-01. Try prod-01,
then correct the request and obtain fresh approval. Keep the denial, the
destination's acceptance and the later readiness observation distinct.
Remove the destination record and require an unknown outcome. A blocked
gateway request says nothing about paths the gateway cannot observe.

At e237475e99 the working design uses PFS for approved versioned artifacts
and optional PPS jobs for isolated checks. New services own the work history,
agent identity, human approvals and target reconciliation. A separately
controlled archive preserves signed evidence. Recheck these claims against
HEAD. Compare the same experience on versioned objects and SQL. Stop the
Pachyderm-specific build if the simpler option delivers equivalent evidence at
lower cost. This is a proposal. No live integration or customer demand has
been established.

## Proposed milestones to revisit

The first review produced an editable pitch, the 17-feature roadmap
`Pachyderm-Product-Roadmap.md` and the offline `Pachyderm-Case-Demo.html`.
If available in the project, use the latest versions of these materials. The
demo is synthetic. Keep customer information out of the repository.

| Estimate | Decision to test |
| --- | --- |
| Weeks 1–2 | Can two partners provide cases and reviewers? Can we link a ticket and an independent target event? Who will maintain the deployment? |
| Weeks 3–8 | Can observation detect seeded gaps without disclosing secrets? Would two partners pay for a pilot? |
| Weeks 9–14 | Can the sandbox gateway prevent changed targets, duplicate effects and new writes by suspended agents? |
| Weeks 15–20 | Can reviewers recover evidence offline and cut median review time in half without false confirmations? Will one buyer continue funding the product? |

Do not equate the customer's improvement over manual review with the value of
Pachyderm itself. Also test the same interface, connectors, gateway and archive
with simpler storage. Keep the milestones conditional on the preceding results.
