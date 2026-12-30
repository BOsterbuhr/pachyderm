# Pachyderm harness 0.1.0

From this directory, run `../pamcodex` for [native pachctl tools](../ops/pachctl-mcp.md) in the active CLI context. Use `../pamcodex --manager` to add [managed agents and conversation DAGs](../ops/mcp-native.md), or `../pamcodex --legacy` for the [older client-owned server](../ops/mcp-agents.md).

A first-party, local agent runtime for the Agent Manager pilot. Python 3.11+ and its standard library are enough. Run commands from this directory. No installation or network access is needed for the demo or tests.

## Interactive browser chat

Run `python3 -m pach_harness chat` here, or `./pam chat` from the Agent Manager root. On the prepared pilot the command opens Console. Send messages, stop active turns and watch each chat’s [live DAG in Console](http://localhost:4000/project/pam-chat/conversations). Each submitted turn creates one input commit in `pam-chat`. The harness reuses each role’s pipeline and adds new roles on demand. The first six roles across the project keep resident workers. Further pipelines use native PPS standby between jobs.

When a worker receives input for an active role, the Mac launches a fresh offline Docker sandbox for that step and handles any model call. The worker saves the agent’s response as `output.txt` in its output commit. An inactive role forwards the turn without calling the model. Use `--local-only` to keep chats off Console and PFS. See the [browser chat guide](../ops/chat.md) for setup, execution limits and model options.

## First run • model as operator

```sh
python3 -m pach_harness tree --console review.html --snapshot run.json
python3 -B -W error -m unittest discover -s tests
```

Open review.html locally. This standalone read-only snapshot includes the full synthetic artifact contents. Select an agent to inspect its public reasons, results, PFS files and PPS jobs. The six-agent example creates 22 events. All agents finish. The capacity finding blocks the planned deployment because the request exceeds the synthetic quota by 100m CPU. The review-notes pipeline computes word and line counts and a SHA-256 digest. It does not validate an infrastructure change. No deployment happens.

The model supplies one typed tool call per turn. The host binds the active caller. Available operations are spawn_agent, list_agents, inspect_agent, wait_agent, cancel_agent, pfs_put, pfs_get, pps_run, pps_inspect and complete. A parent can inspect its descendants. Siblings cannot read each other's files or cancel one another. The only permitted pipeline operates on the caller's own file. PFS and PPS in this prototype are local simulations. A production server must authenticate every operation and verify native jobs at pinned output commits.

The default driver is deterministic. To have an actual model select agents and tools, supply a trusted model endpoint and a non-sensitive goal.

```sh
python3 -m pach_harness tree --model MODEL_ID \
  --endpoint http://127.0.0.1:8000/v1/chat/completions \
  --goal "Delegate two short reviews of a sample plan. Publish a combined note and request review-notes." \
  --key trial-1 --console trial-1.html
python3 -m pach_harness tree --inspect RUN_ID --console another-copy.html
```

The provider receives goal data, assigned tasks, public history, tool arguments and results. A tree can use up to 10 agents and 20 model calls per agent, costing up to 200 calls per session before interrupted deliveries or restarts. Keep this in mind for paid endpoints. A new run uses fresh state. Reuse the same key, goal, model and endpoint to continue a paused driver. Tree writes use new output filenames to avoid overwriting prior snapshots. Existing snapshot reads are offline. Local driver leases expire after 90 seconds. They cannot guarantee exactly-once execution across process failures. Do not run multiple independent drivers against a production target.

**Scope.** tree.py models a bounded interleaved scheduler. tree_provider.py invokes a Chat Completions-compatible endpoint with a typed JSON contract. Each requested operation has a short public purpose. The scripted and model-driven tree modes share that interface. Neither this project nor a connected chat automatically captures subagents created privately by another product. The [MCP stdio adapter](../ops/mcp-adapter.md) handles explicit calls from an admitted host for simulated trees.

## Separate staging approval exercise

```sh
python3 -m pach_harness demo
python3 -B -W error -m unittest discover -s tests
```

The scripted planner reads synthetic ticket CHG-1842 and delegates to a runner. The runner reads a simulated staging Deployment and proposes a change from three to five replicas. The demo submits a substituted production target to the local review fixture. It invalidates that decision. The runner proposes staging again. The test driver approves only that simulation. Expect seven model steps, nine events, a complete session and zero external writes. There is no Kubernetes client in this project.

## Review a request yourself

```sh
python3 -m pach_harness start --key my-first-review
python3 -m pach_harness inspect RUN_ID
python3 -m pach_harness resume RUN_ID --approve PROPOSAL_DIGEST
python3 -m pach_harness replay RUN_ID
```

Substitute the returned run_id and review.digest. To reject a pending request use `resume RUN_ID --deny PROPOSAL_DIGEST`. Use `suspend RUN_ID` and then `resume RUN_ID` without a decision to invalidate a pending proposal and continue from its checkpoint. The previous digest will no longer work. Reusing a submission key with identical input returns the same session. Choose a fresh key to start over. Supply `--db /private/path/state.sqlite` before the command to choose the local store. The default is harness.sqlite3 in the current directory.

Inspect and replay read the same stored event timeline offline. Neither calls a model or tool. This is historical inspection of trusted local state. The database is mutable and provides no independent audit verification.

## Use an optional model endpoint

```sh
python3 -m pach_harness run "Draft a brief test plan for a file parser" \
  --model MODEL_ID --endpoint http://127.0.0.1:8000/v1/chat/completions --limit 8
```

Supply your own Chat Completions-compatible server. The adapter accepts HTTPS and literal loopback HTTP. Configure PAM_MODEL_API_KEY through your process environment only if the endpoint requires it. Only send non-sensitive work to a trusted endpoint. Task, scope, tool schemas and bounded session history are sent to the selected provider. The endpoint and model ID are recorded in the local profile. Never embed credentials in either. A networked resume requires the same endpoint and model.

The separate run command exposes no tools or action authority. It supports one child, completion and failure. The tree command exposes the ten local operations above and supports up to ten agents total, including the root, across three levels below it. The provider returns one structured JSON step per call. Native tool calls, explicit non-stop completions, refusals and unknown fields fail closed. A rejected step ends the session. The provider may still bill for unfinished work. All adapter tests use mocks.

## Extend the runtime

- **engine.py** owns the model loop, global step limit, one planner and at most one runner. Use Harness.step for checkpointed execution and Harness.advance to drive it until a pause or terminal state.
- **models.py** accepts a Model with next_step(context). Each context contains the current agent, task, allowed step kinds, scope, role-specific tool schemas, remaining steps and that role's history. The parent receives the child's public output.
- **tools.py** exposes trusted, explicitly registered read-only plugins. Only required scalar parameters are supported. The registry checks role, field names and types, with a 16 KiB object limit. A Python plugin runs with full host privileges. Never load untrusted code or give a plugin a write credential.
- **store.py** checkpoints public events and session state atomically in SQLite. Competing writers cannot commit the same version. Model calls and reads may repeat after interruption. Do not put a side effect in these callbacks.
- **manager.py** emulates a staging proposal and digest match locally. The operator and agent share one machine. This is a fixture with no authentication, target access, real approval, receipt, signing or timeout enforcement for grants.

```python
from pach_harness.tools import ToolRegistry

tools = ToolRegistry()
tools.register("lookup", description="Read one example record",
               agents={"runner"}, parameters={"name": "string"},
               handler=lambda args: {"found": args["name"] == "cart"})
assert tools.invoke("runner", "lookup", {"name": "cart"}) == {"found": True}
```

Construct Harness with a Store, model, registry, SimulationManager and a unique profile string. Keep profile identifiers stable only for identical provider, plugin and policy configurations. Give each new session a unique key. Never store secrets in tasks, model responses or tool results. Local checkpoints are plaintext. Use a private directory and a trusted database.

## Live synthetic pilot

The [integrated pilot](../ops/integration.md) runs the fixed six-agent scenario through real PFS and PPS with one OpenShell microVM per turn. These are separate commands from the local examples above. See [setup and scope](../README.md) before starting services.

## Production integration

The production boundary still needs a broker and manager. Replace local delegation with a recorded child request, put each attempt in OpenShell, pin inputs and receipts via PFS and PPS, and verify returned proposals outside the runtime. Move the authoritative budget, suspension, identity and grant decisions to the manager. Keep target credentials in a separate gateway. Reconcile effects against the target audit stream and verify exports offline. No live manager, Pachyderm cluster, OpenShell gateway or model is bundled.
