# Run prebuilt agents through Pachyderm MCP

This guide covers the client-owned MCP server. For the shared manager, follow [the platform guide](agent-platform.md). With a manager profile present, `./pam codex` selects the shared service.

To explicitly select the older server from the Agent Manager root, run the following command.

```sh
codex -c "mcp_servers.pachyderm.command=$PWD/pam" -c 'mcp_servers.pachyderm.args=["mcp"]'
```

This launches Codex with the local MCP server enabled for that process. It keeps the current directory and leaves global client settings alone. For another stdio MCP client, set the command to the absolute path of `pam` and pass `["mcp"]` as arguments. Keep stdin and stdout private. The client starts and stops the server. There is no public HTTP endpoint.

Open the [project DAG](http://localhost:4000/project/pam-chat) or [jobs](http://localhost:4000/project/pam-chat/jobs) in Console. On the local pilot, sign in as `reviewer@pam.local`. The password is in the private runtime's `native/oidc/reviewer.json`. Keep it out of model prompts. From the Agent Manager directory on the Mac, copy it with `jq -j .password .runtime/native/oidc/reviewer.json | pbcopy` and clear the clipboard after pasting.

**Use synthetic inputs.** The authenticated project stores the original task, upstream data, responses and public execution receipts. Anyone with the corresponding project and repo access can read them. Never put secrets in these fields.

## Try a six-agent graph

Paste this into the connected client. Pick a new conversation ID to start a separate history.

> Use pachyderm_run with conversation sample-sales and request_id day-one. Send the message [3,3,7,11,null]. Create profile, statistics and quality as independent steps. Feed all three into report, then send report to analyst and analyst to reviewer. Give each step the same name as its agent. Poll pachyderm_status with wait_seconds 15 until the run finishes. Read the actual statistics and reviewer outputs. Show me the mean, any data issues and the link to the output commit. Use only these tools for this work.

For a follow-up, ask the model to call `pachyderm_run` again with conversation `sample-sales`, request ID `day-two`, message `[4,6,8,10]` and no steps. This reuses the last active steps and creates another input commit. To add a new step, supply the new definition and the names of its parents. All ancestors run on the new message. Installed steps outside the selected graph pass data through without launching an agent.

The [synthetic demo](mcp-demo.py) drives the real stdio server without a model client. It creates four pipelines and tests two messages and a duplicate delivery. Close other clients using the default workspace first.

```sh
python3 -B -S ops/mcp-demo.py --conversation mcp-demo
```

Reusing the same conversation and request IDs returns earlier receipts. For a fresh live test choose a different conversation.

## Tools and inputs

Each agent has its own MCP tool for a single root step. All eight also work as named steps in `pachyderm_run`.

| Tool | Work performed |
| --- | --- |
| `pachyderm_profile` | Inspect JSON rows and fields or text length and word counts. |
| `pachyderm_statistics` | Compute numeric counts, range, mean and median. |
| `pachyderm_quality` | Check for missing fields, duplicate rows and malformed JSON. |
| `pachyderm_report` | Combine bounded excerpts from named parents in a Markdown report. |
| `pachyderm_planner` | Use local Llama to propose a plan and completion checks. |
| `pachyderm_analyst` | Use local Llama to analyze supplied material and identify uncertainty. |
| `pachyderm_reviewer` | Use local Llama to critique results and recommend corrections. |
| `pachyderm_record` | Save a public decision, external observation or final answer verbatim. |
| `pachyderm_run` | Define, extend or reuse a conversation's active DAG. |
| `pachyderm_status` | Read progress, errors, verified terminal outputs and receipts by conversation and request ID. Set `step` for a specific output and optionally `wait_seconds` from 0 to 20. |
| `pachyderm_dag` | Read the pipeline definitions, latest state and ten audit events. Supply the returned `before` cursor for the next older page. |

A single-agent call takes `conversation`, `request_id` and `message`. For example, send these arguments to `pachyderm_run` for a custom graph.

```json
{
  "conversation": "sample-sales",
  "request_id": "day-one",
  "message": "[3,3,7,11,null]",
  "steps": [
    {"name": "profile", "agent": "profile"},
    {"name": "statistics", "agent": "statistics"},
    {"name": "quality", "agent": "quality"},
    {"name": "report", "agent": "report", "needs": ["profile", "statistics", "quality"]},
    {"name": "analyst", "agent": "analyst", "needs": ["report"]},
    {"name": "reviewer", "agent": "reviewer", "needs": ["analyst"]}
  ]
}
```

Use IDs of 1–64 letters, digits, underscores or hyphens starting with a letter or digit. Use one conversation per chat and a fresh request ID for each message. Step names use 1–16 lowercase letters excluding `in` and `input`. Names keep the same agent and parent set for their lifetime. Choose a new name for a different dependency. Each graph can contain up to 12 steps with up to four parents per step. Inputs are limited to 4,000 characters. Each Llama step uses the message, up to 2 KiB of combined parent excerpts and a 512-token answer budget. A deterministic data agent analyzes its immediate parents when present, otherwise the message. Record always preserves the message.

## What runs and what is logged

1. The server validates the graph and records the request in a private SQLite ledger before dispatch. Each approved step maps to one native PPS pipeline in `pam-chat`. Model calls cannot choose a shell command, image, credential or cluster.
2. A new `/turn.json` input commit triggers the graph. Each worker runs a fixed adapter and waits for the host. The host checks the worker's offer against the exact commit, upstream results and pipeline spec. Jobs triggered by installing a new pipeline cannot replay an earlier agent.
3. During the job, the Mac broker dispatches an MCP tool call to a packaged agent in a fresh [OpenShell microVM](openshell.md). The authenticated gateway and its keys stay on the Mac. The guest receives data over stdin and has no provider or cluster credentials. For planner, analyst and reviewer, the guest prepares the prompt. The host checks the prompt, performs one local Llama 3.1 8B inference, and sends the answer back to the same VM. The guest completes the MCP response. The broker checks the policy and verifies removal from the gateway inventory.
4. The worker writes the response to `/output.txt`, its record to `/agent.json`, cumulative data to `/turn.json` and hashes to `/digest.txt`. The host checks the job, spec, commit provenance and bytes. Inspect both the agent status and the verification flag. A valid output commit can record an agent failure. A failed parent prevents dependent agents from running.
5. The separate `mcp-audit-…` repo stores addressed JSON events under `/events`. Calls, rejected requests, replays, reads and run results have ordered IDs and parent links. Read access does not trigger the work pipelines. Each accepted call links to the input and each step links to its parent outputs. Rejected arguments are represented by a digest. A model can explicitly send additional observations to Record. The server cannot see hidden reasoning, unrelated tools, or unsent messages. These are local operational logs, without independent signatures or reviewer attestation.

## Operator notes

The server uses the [authenticated local pilot](native-auth.md), a dedicated `pam-chat` publisher provisioned once by [chat-project.py](chat-project.py), the pinned worker image on `desktop-worker`, and the registered OpenShell 0.1.10 VM gateway on port 17671. Llama agents also need the [Mac model files](chat.md#prepare-the-pilot-once). To restart the gateway when it is stopped, run `sh ops/start-vm.sh "$PWD/.runtime"` and keep that process open. To restore the browser forward when port 4000 is free, run `kubectl --context docker-desktop -n pam-e237-pilot port-forward --address=localhost service/pachyderm-proxy 4000:8080`. The MCP server opens its own private pachd tunnel.

The operator selects the history with `./pam mcp --workspace default`. Each workspace allows one writer and stores a cluster-bound ledger in `.runtime/native/mcp-<workspace>`. Workspaces share the local project and gateway. They do not provide tenant isolation. PPS can schedule siblings concurrently. Each host processes agents serially to bound VM and model memory. It checks an 18-minute run deadline and accepts up to eight outstanding runs, one per conversation. Workers scale down when idle. Native pipeline history remains. Keep the client open while work is in progress.

If a response is lost, repeat the same tool and arguments with the same IDs. A changed request using a consumed ID is refused. An interrupted host marks unfinished work interrupted on restart and preserves known attempts and commit references. Inspect the original jobs and [OpenShell recovery records](openshell.md#recover-a-failed-attempt) before starting different work. If `audit_pending` is true, a subsequent tool call retries the pending projection from the local ledger. Preserve that directory. The [simulation-only actor interface](mcp-adapter.md) retains its own admission rules.
