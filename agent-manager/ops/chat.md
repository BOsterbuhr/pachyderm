# Browser chat and live agent DAGs

From the Agent Manager root, run this on macOS or Linux with Python 3.11 or newer.

```sh
./pam chat
```

The command opens a private tab in your default browser. It checks the Docker Desktop pilot and uses `kubectl` to forward the Qwen model in the existing Console pod to a temporary loopback port. The default requires the [local Agents installation](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot) in `pam-e237-pilot` and a Kubernetes identity allowed to read the pilot deployment, list the Console pods and forward a pod port. No Console sign-in or port 4000 forward is needed. The harness starts no new cluster workload.

Keep the terminal open. If the browser does not appear, open the private link printed in that terminal. Anyone on the machine with the link can read the stored chats for this model and send requests until the command stops. Keep it private. Use **Ctrl+C** in the terminal to close the server and its model forward. Closing a browser tab alone leaves them running.

## Watch the graph grow

1. Choose **Try a team**, or select **Team** and enter “Compare a batch pipeline with a streaming pipeline for a daily report. Give two tradeoffs.”
2. Send the message. Select the coordinator, each specialist or the assistant in **Agent DAG**. The panel shows the task, public output, status and reported token counts. Use **Follow live** to resume following the current node. On small screens, open **Agent DAG** from the header.
3. Ask a follow-up in **Direct** mode. Its message connects to the previous completed answer. Select **New chat** to start a separate conversation and graph. Reopen earlier conversations from the sidebar.
4. Use **Stop** to cancel a queued or active turn. An in-flight provider may still charge for work already started. A cancelled or failed turn stays visible, and the next message resumes from the last completed answer. Interrupted turns are never replayed automatically.

| Mode | Work per message | Model requests |
| --- | --- | --- |
| Auto | A coordinator selects up to three roles from a fixed list. The assistant uses the selected findings. | 2–5 |
| Team | A coordinator picks two specialists. The assistant combines their findings. | 4 |
| Direct | The assistant answers the user directly. | 1 |

Each node after the message represents a model call. The graph shows dependencies. Independent branches use the same model and run sequentially on the single worker. The specialists receive the user task and recent history, without seeing each other's drafts. The assistant receives their findings. This is a local text workflow. No generated code is run and no PFS or PPS resources are created. The graph stays in the harness. The Console's [saved agents](console-agents.md) have separate histories and publishing controls.

The local model is small. Check facts, calculations and proposed commands before using them. Each prompt can contain up to 4,000 characters. The model receives at most six previous completed exchanges and may see shorter excerpts for long chats. Each turn has a five-minute budget.

## Model and storage options

```sh
./pam chat --no-open --port 8740
./pam chat --model my-local-model --endpoint http://127.0.0.1:8000/v1/chat/completions
./pam chat --model gpt-6.3-astra
```

Run one command at a time. Custom endpoints must support Chat Completions text streams with final usage counts and the end marker. Supply a trusted HTTPS endpoint or a literal loopback address for HTTP. For explicit providers the process sends the value of `PAM_MODEL_API_KEY`, if set, as the bearer credential. Unset it when running a local provider that needs no credential. The built-in pilot never sends it. The Astra shortcut requires a funded OpenAI API account and this environment variable. A hosted model receives messages, recent context and specialist notes. API charges may apply.

History lives in a private SQLite database under `.runtime/chat` in this checkout. It includes conversation text and model outputs in plain text. Keep secrets out of messages. A different model or endpoint gets a separate conversation list. To choose another private location, supply `--data-dir` with an owner-only directory. If a Console replacement closes the tunnel, rerun the command and select the conversation from history.
