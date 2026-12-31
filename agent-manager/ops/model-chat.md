# Run a conversation DAG with a remote model

Open **Agent Manager → Model chat** ([local pilot](http://localhost:4000/manager/#chat)) as the configured Console reviewer. This feature runs in the Manager service. It works independently of the Mac chat launcher and the separate sandbox broker used by saved workflows. Deploy the matching Manager and MCP client from this checkout.

## Connect

1. Select **Connect model**. Enter a connection name, the exact served model ID, and the full HTTPS Chat Completions URL, such as `https://inference.example.org/v1/chat/completions`. The Manager pod must be able to resolve the host, reach it, and verify its TLS certificate.
2. Enter an optional bearer API key over HTTPS or localhost, or select the operator-mounted Secret described below. Keep keys out of the endpoint, prompt and MCP arguments. A key entered in Console stays in Manager memory and needs to be entered again after a Manager restart.
3. Set a maximum of 1–8 specialists per turn. **Test & save** sends a short inference request. Success replaces the shared connection. A failed test preserves the previous one. **Disconnect** removes the connection for new messages. Active turns finish using their original provider.
4. Select **New chat** or use the empty composer. To see fan-out, try “Have an analyst compare three synthetic deployment options and a reviewer independently identify risks. Ask an editor to combine both findings.” For the next message, ask for an additional specialist. The model chooses the actual roles. A simple request can go directly from planner to assistant.
5. Pick a node to view its pipeline, native job, commit and verified output. Select an earlier turn in **Recent messages** to see the plan used at that time. The page shows the most recent 25 turns. PFS keeps the complete input and output commit history. Use **Project DAG** to see the installed topology including inactive roles.

Use synthetic data on the pilot. Messages, tasks and outputs are visible to project readers. The provider sees messages, up to twelve recent completed exchanges within a 24,000-character history budget, and relevant upstream results. A turn can incur a planner call, up to eight specialist calls and a final response call. The endpoint must accept non-streaming OpenAI-compatible Chat Completions with `max_tokens` and return one complete assistant text choice with `finish_reason` set to `stop`. The planner must return valid JSON. Provider-side tool execution is disabled. Arbitrary code and shell commands are outside this chat mode.

## Use a private service or mounted credential

Public endpoints require HTTPS with globally routable addresses. Only the deployment operator can authorize an exact private endpoint. The portable Helm chart offers an optional Manager-only credential, independent of the saved-workflow worker's `model` settings. Create a dedicated Secret in the release namespace using a secret manager. Reference its name and keys in the release values.

```yaml
chat:
  endpoint: https://inference.example.org/v1/chat/completions
  model: my-served-model
  existingSecret: model-chat-credentials
  apiKeyKey: api-key
  caKey: ca.crt
```

Omit `caKey` for a publicly trusted certificate. Select **Use the operator-mounted Kubernetes Secret** in Console, use the exact model and URL, leave the key blank, and test. The Manager only reads the projected credential for that pair. Restart Manager after rotating a mounted credential. Reconnect after changing the endpoint or model. Previous conversations stay bound to their original model and endpoint. Allow outbound DNS and HTTPS to the provider from Manager, and restrict the internal datum listener to trusted project workers.

For an operator-managed installation, the corresponding Manager environment variables are `PAM_CHAT_PRIVATE_ENDPOINT` (full exact URL), optional `PAM_CHAT_CA_FILE` (mounted CA path), and the pair `PAM_CHAT_SECRET_MODEL` and `PAM_CHAT_API_KEY_FILE` (model and dedicated read-only key path). Neither the PPS transforms nor the model receive Pachyderm credentials.

## Follow a turn

The Manager stores an idempotent reservation before starting work. The `turns-<suffix>` repository receives one message commit. Its `chat-<suffix>-planner` pipeline requests a plan after the matching datum arrives. The Manager validates names, dependencies and size limits, waits for the planner job, and verifies the files and direct provenance before it creates or updates any agent pipelines.

The planner is a native input with propagation disabled on the first branches. Once the graph is ready the Manager writes one control commit to `gate-<suffix>`. This starts the downstream commit set against the verified plan. A role can consume up to four predecessor results. The assistant joins the terminal roles. Each active pipeline writes `turn.json`, `agent.json`, `output.txt` and `digest.txt`. The Manager verifies the job, specification, provenance and exact file contents. The planner and dispatched roles have separate commit-set IDs. Updates can create maintenance jobs. Obsolete inputs cannot authorize inference.

A new message can rewire the same named pipelines and add new ones. Previous commits remain available. Idle workers can scale to zero. Each native worker runs a fixed adapter. The Manager waits for its input before invoking the external service and returns only the result for that turn and pipeline. No model-supplied transform is executed. A restart marks active turns interrupted. Inspect their commits before resubmitting. There is no automatic replay of an uncertain billed call.

## Continue from MCP

Run `./pamcodex --manager` with a matching [client profile and active project](mcp-native.md). Both tools use the same ledger as Model chat. Only the reviewer can configure a connection. Submitting a message from MCP authorizes work with the shared external model and may incur charges.

- Call `pachyderm_chat_send` with `{"request_id":"example-1","message":"Compare two synthetic designs"}`. Save the returned `conversation`, `id` and `console` link.
- Poll `pachyderm_chat_inspect` with `{"conversation":"<conversation>","id":"<turn>"}`. Use `pipeline@commit` from each completed node for native job and file inspections.
- For a follow-up, call `pachyderm_chat_send` with the same `conversation`, a fresh `request_id` and the next `message`. Reuse a request ID only for exact redelivery, including whether the initial conversation ID was omitted.

If verification stalls, check the project DAG, worker image availability, scheduling, model connectivity and the internal route from PPS to Manager on port 8081. An existing successful native job can still be awaiting file verification. Inspect the recorded failure before starting new work.
