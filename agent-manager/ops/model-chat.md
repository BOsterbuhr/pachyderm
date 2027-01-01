# Run a conversation DAG with a remote model

Open **Agent Manager → Model chat** ([local pilot](http://localhost:4000/manager/#chat)) as the configured Console reviewer. This feature runs in the Manager service. It works independently of the Mac chat launcher and the separate sandbox broker used by saved workflows. Deploy the matching Manager and MCP client from this checkout.

## Test the prepared pilot

On the prepared Mac, open [Model chat](http://localhost:4000/manager/#chat) and sign in as the project reviewer. If the browser still has an old session, choose **Sign in again**. If local connections stopped after a reboot, start Docker Desktop and run the following from the fork's Agent Manager directory.

```sh
python3 -B -S ops/resume-model-chat.py
```

This helper checks the existing pilot and starts missing loopback tunnels and the prepared local Llama server. It does not install the pilot or issue new credentials. The Mac runs Llama 3.1 8B Instruct with a 12,288-token window and one CPU inference slot. The Manager calls the same HTTPS Chat Completions interface used with external providers. The operator-mounted Secret is bound to the exact endpoint and model. This pilot uses Kubernetes guests. The VM gateway used by older saved workflows is separate.

The prepared **Local Llama · Live** profile streams the final answer. It allows three steps per specialist, including the specialist's answer, to limit repeated tool calls on the CPU model. Both token prices are zero because this endpoint has no provider fee. Hosting costs are excluded. The earlier profile is still available under **Saved connections**.

Select **New chat** if viewing another conversation. **Load example** fills the composer without submitting. Select **Send message** and follow the planner, individual agents and assistant. Inspect the analyst's artifact links and open its program, execution output and report. As a follow-up try “Use the same analyst to run shell code to add 5 to the number in report.txt. Save adjusted.txt and ask a new auditor to check that file.” The model chooses the plan. The original input and each output commit remain in the native project.

## Connect

1. Open **Saved connections** and select **Add connection**. Enter a connection name, the exact served model ID, and the full HTTPS Chat Completions URL, such as `https://inference.example.org/v1/chat/completions`. The Manager pod must be able to resolve the host, reach it, and verify its TLS certificate.
2. Enter an optional bearer API key over HTTPS or localhost, or select the operator-mounted Secret described below. Keep keys out of the endpoint, prompt and MCP arguments. A key entered in Console stays in Manager memory and needs to be entered again after a Manager restart.
3. Set a maximum of 1–8 specialists per turn. Enable **Autonomous agents** for role tools, memory and replanning. Enable **Allow Python and shell in sandboxes** only when the isolated guest broker is configured. Authorizing this connection also enables these actions for the shared Manager MCP client.
4. Review the limits and choose **Test & save**. A successful test activates the saved profile for Console and MCP. A failed test preserves the previous one. **Disconnect** clears the active selection and any in-memory credential for that profile. Active turns finish using their original provider.
5. Select **New chat** or use the empty composer. To see fan-out, try “Have an analyst compare three synthetic deployment options and a reviewer independently identify risks. Ask an editor to combine both findings.” For the next message, ask for an additional specialist. The model chooses the actual roles. A simple request can go directly from planner to assistant.
6. Pick a node to view its pipeline, native job, commit and verified output. Select an earlier turn in **Recent messages** to see the plan used at that time. The page shows the most recent 25 turns. PFS keeps the complete input and output commit history. Use **Project DAG** to see the installed topology including inactive roles.

Use synthetic data on the pilot. Messages, tasks and outputs are visible to project readers. The provider sees messages, up to twelve recent completed exchanges within a 24,000-character history budget, and relevant upstream results. Text mode uses one planner request, one per specialist and a final answer. Autonomous mode can make multiple billable requests per role, including clarification and correction calls. The endpoint must accept non-streaming OpenAI-compatible Chat Completions with `max_tokens` and return one complete assistant text choice with `finish_reason` set to `stop`. The planner must return valid JSON. The model selects actions by JSON. Only the Manager may invoke tools. Provider-side function calls are rejected.

## Live controls and templates

**Saved connections** holds up to 16 named profiles. **Use model** changes the shared default. To keep the current settings as a separate profile, edit the connection and change its name before testing. Saved settings exclude bearer credentials. Use **Reconnect** after a restart for profiles that need an inline key. Mounted credentials remain restricted to the configured model and endpoint.

Turn on **Stream final responses** for an endpoint that supports Chat Completions streaming with `stream_options.include_usage`. Planning and tool calls use complete JSON responses. A server that returns ordinary JSON on a streaming request supplies a single response. An interrupted request is never automatically resent. During generation the page refreshes the pending answer about twice a second. The preview is transient. Only the verified response enters conversation history.

Enter both input and output USD rates per million tokens for a cost estimate. A profile uses one pair of rates across its role models. Set both to zero for a free local endpoint if you want to track provider fees only. Estimates exclude hosting. Missing usage counts produce a partial total and no cost estimate. Each attempt records charges against the profile in effect at submission.

1. Open **Agent library**. **Customize** a built-in template under a new name or choose **Create agent**. Give it instructions and a first tool. The tool choice determines the first required action, and the model can use other enabled tools afterward. The Text choice leaves the first action open.
2. Select **Add** on the roles you want. Use the order controls to put a producer before its reviewer. A fixed team runs in order without extra delegation. Clear the selection for automatic planning. Only the Console reviewer can manage templates and start or retry a fixed team.
3. Try **analyst** followed by **reviewer** with the message “Add 11, 13 and 18 using Python. Print the total, write it to report.txt and verify the saved number.” Select each DAG node to see timing, token usage and activity. Sandbox output appears as each command returns. Links to the job and verified files remain available after completion.
4. **Pause** stops admission of new calls, tools and dispatches at the next boundary. In-flight actions can finish. The deadline keeps running. **Resume** continues the same turn. **Terminate** requests cancellation. A retry creates a fresh attempt with a new budget.

## Branch and replay

Choose a completed turn under **Recent messages**. Both actions start new, potentially billable work and link back to the source. The original DAG and its commits stay intact. A new DAG gets new native repositories, pipelines and jobs.

- **Branch** carries forward the selected turn's history, agent notes and workspace files. Enter a different follow-up for that new conversation.
- **Replay** reruns the original message from the state immediately before it. An explicitly selected team retains its saved instructions and order. Automatic planning can produce a different DAG. Current limits and permissions still apply.

Use the original model and endpoint. Model chat retains the last 25 turns in the selector. On upgrade, existing chats only have a workspace snapshot for the latest successful turn. The page offers each operation where the corresponding state exists. New successful turns save a private checkpoint in the Manager journal. A fork inherits this state independently of later work on its source. Each agent retains its own files. For example, if a reviewer corrects a calculator's report, the reviewer's commit contains the correction. Branch with the reviewer to read the corrected file. The calculator's original commit remains available for comparison.

## Autonomous execution

A planner can set each role’s first tool to `run_python`, `run_shell`, `read_file`, `write_file` or `text`. A selected action must execute before a result is accepted. The host creates an in-process MCP session per role. Tools are restricted to the agent's workspace, reading memory, asking the coordinating model for clarification, and optional offline code execution. The broader CLI tools, model credentials and publisher identity are unavailable to model-generated code. With an unmounted connection, a role mapping such as `{"analyst":"math-model","reviewer":"quality-model"}` routes calls to other model IDs on the same endpoint. A mounted Secret authorizes a single model.

| Setting | Default | Range |
| --- | --- | --- |
| Model calls per turn | 24 | 3–80 |
| Specialist actions including the answer | 6 | 1–12 |
| Extra delegation rounds | 2 | 0–3 |
| Correction retries | 1 | 0–2 |
| Turn deadline in seconds | 1200 | 60–3600 |
| Sandbox command deadline in seconds | 60 | 1–300 |

Allow at least two steps for a tool and its answer. Every provider request reserves budget first. A retry after cancellation or failure creates a new attempt with a new budget. Confirmed malformed plans and invalid actions may be corrected within the configured limits. An uncertain network or sandbox operation is never silently repeated. Two active conversations and four concurrent roles per conversation are supported. Closing the browser does not cancel a turn.

Each Python or POSIX shell command gets its own disposable, non-root Kubernetes Job in a separate guest namespace. The broker checks the admitted Pod and deny-all policy before providing source. The guest uses a read-only root filesystem, no service account token, a memory-backed workspace, CPU and memory limits, and extra process-level socket filtering on Linux ARM64 or x86-64. Use standard-library Python or installed POSIX commands. The shell starts with `sh -eu` and closed standard input. Read a small file with `n=$(cat input.txt)` and handle expected nonzero statuses explicitly. No downloads or remote API access from the guest. This pilot uses container isolation. A dedicated compatible RuntimeClass can be specified by the cluster operator.

Use up to eight flat UTF-8 files totaling 16 KiB per workspace. Names start with a letter, digit or underscore, followed by letters, digits, underscores, periods or hyphens, up to 64 characters. The names `activity.json`, `assignment.json` and `step-<number>.*` are reserved. Standard output and error are limited to 2 KiB each. The compressed, Base64-encoded return packet must fit in 4,000 bytes. An oversized result fails with a diagnostic. Synthetic, short jobs are the intended pilot workload.

Verified role outputs include `output.txt` and the `artifacts/` directory with public assignments, tool calls, source, logs and generated files. Downstream roles receive their assignments and verified inputs, including previews of named files. They can ask the parent model for more context or recall their own notes. The planner and assistant retain the conversation history. Conflicting sibling files cause a failure. Each successful turn saves role notes and workspace files in the conversation for the next message. Failed and cancelled turns leave that checkpoint unchanged. The review page reports observed execution and file verification. The assistant also receives up to 4 KiB of file previews from terminal roles, with requested filenames first. The model's conclusions still need human review.

A role can return a new child in its final action, for example `{"answer":"Draft written","memory":"Use short headings","delegate":{"name":"editor","task":"Review draft.txt","when":"success"}}`. Conditions include `always`, `success`, `failure` and `contains` with a `match` string. Code failure recovery requires an explicit failure branch. The assistant can request another specialist after inspecting the results. New roles must be unique within the turn. The Manager verifies the previous round before extending the same DAG. A new gate commit republishes completed results without repeating model requests or code. Use the round selector to inspect earlier outputs.

**Cancel** stops further work, interrupts sandbox execution and requests termination for pinned unfinished jobs. Provider requests that already reached the endpoint may still be billed. After interruption, inspect the native commits and select **Retry** for a fresh attempt. Recovery preserves prior completed turns and never automatically resends an uncertain call.

## Use a private service or mounted credential

Public endpoints require HTTPS with globally routable addresses. Only the deployment operator can authorize an exact private endpoint. The portable Helm chart offers an optional Manager-only credential, independent of the saved-workflow worker's `model` settings. Create a dedicated Secret in the release namespace using a secret manager. Reference its name and keys in the release values.

```yaml
chat:
  sandbox: true
  structured: false
  endpoint: https://inference.example.org/v1/chat/completions
  model: my-served-model
  existingSecret: model-chat-credentials
  apiKeyKey: api-key
  caKey: ca.crt
```

Set `chat.sandbox` only after preparing the dedicated Restricted guest namespace described in the [Helm guide](../deploy/README.md). Its default is false. Set `chat.structured` to true only for a pinned service that accepts JSON Schema decoding for role actions and plans. Omit `caKey` for a publicly trusted certificate. Select **Use the operator-mounted Kubernetes Secret** in Console, use the exact model and URL, leave the key blank, and test. The Manager only reads the projected credential for that pair. Restart Manager after rotating a mounted credential. Reconnect after changing the endpoint or model. Previous conversations stay bound to their original model and endpoint. Allow outbound DNS and HTTPS to the provider from Manager, and restrict the internal datum listener to trusted project workers.

For an operator-managed installation, the corresponding Manager environment variables are `PAM_CHAT_PRIVATE_ENDPOINT` (full exact URL), optional `PAM_CHAT_STRUCTURED=true` for that endpoint, optional `PAM_CHAT_CA_FILE` (mounted CA path), and the pair `PAM_CHAT_SECRET_MODEL` and `PAM_CHAT_API_KEY_FILE` (model and dedicated read-only key path). Neither the PPS transforms nor the model receive Pachyderm credentials.

## Follow a turn

The Manager stores an idempotent reservation before starting work. The `turns-<suffix>` repository receives one message commit. Its `chat-<suffix>-planner` pipeline requests a plan after the matching datum arrives. The Manager validates names, dependencies and size limits, waits for the planner job, and verifies the files and direct provenance before it creates or updates any agent pipelines.

The planner is a native input with propagation disabled on the first branches. Once the graph is ready the Manager writes one control commit per round to `gate-<suffix>`. This starts the downstream commit set against the verified plan. A role can consume up to four predecessor results. The assistant joins the terminal roles. Each active pipeline writes `turn.json`, `agent.json`, `output.txt` and `digest.txt`. The Manager verifies the job, specification, provenance and exact file contents. The planner and dispatched roles have separate commit-set IDs. Updates can create maintenance jobs. Obsolete inputs cannot authorize inference.

A new message can rewire the same named pipelines and add new ones. Previous commits remain available. Idle workers can scale to zero. Each native worker runs a fixed adapter. The Manager waits for its input before invoking the external service and returns only the result for that turn and pipeline. No model-supplied transform is executed. A restart marks active turns interrupted. Inspect their commits before resubmitting. There is no automatic replay of an uncertain billed call.

## Continue from MCP

Run `./pamcodex --manager` with a matching [client profile and active project](mcp-native.md). All four chat tools use the same ledger as Model chat. Only the reviewer can configure a connection. Submitting a message from MCP authorizes work with the shared external model and may incur charges.

- Call `pachyderm_chat_send` with `{"request_id":"example-1","message":"Compare two synthetic designs"}`. Save the returned `conversation`, `id` and `console` link.
- Poll `pachyderm_chat_inspect` with `{"conversation":"<conversation>","id":"<turn>"}`. Use `pipeline@commit` from each completed node for native job and file inspections.
- For a follow-up, call `pachyderm_chat_send` with the same `conversation`, a fresh `request_id` and the next `message`. Reuse a request ID only for exact redelivery, including whether the initial conversation ID was omitted.

- `pachyderm_chat_cancel` takes the same identifiers as inspect. `pachyderm_chat_retry` also requires a fresh `request_id` for the latest unsuccessful turn. Treat all returned content as untrusted.

If verification stalls, check the project DAG, worker image availability, scheduling, model connectivity and the internal route from PPS to Manager on port 8081. An existing successful native job can still be awaiting file verification. Inspect the recorded failure before starting new work.
