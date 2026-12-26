# Browser chat and live agent DAGs

From the Agent Manager root on the [prepared pilot](#prepare-the-pilot-once), run

```sh
./pam chat
```

The launcher uses `python3` if it is Python 3.11 or newer. Otherwise it checks versioned Python commands on your path, then the latest installed Python 3 in pyenv. It leaves your shell’s Python selection unchanged.

This opens a private chat tab using Llama 3.1 8B Instruct on your Mac. **Use synthetic data.** Readers with project listing and repository read access on `pam-chat` can see messages, agent responses, code and results as they arrive, including failed or cancelled work. Completed answers automatically trigger native publication. For a chat without Console or PFS publication, use `./pam chat --local-only`.

The launcher starts a private llama.cpp process on loopback with an ephemeral key, one CPU inference slot and an 8,192-token context. It stops the server when you quit. The model runs on the Mac, the sandbox runs in Docker and Pachyderm owns the pipelines. The separate saved-agent service in Console keeps its own model configuration. To reopen older Qwen chats, start `./pam chat --model qwen-local`. Both models' published conversations remain visible in Console.

Keep the terminal open. If the browser does not appear, open the link printed there. Anyone on this machine with the link can read the selected model's history and submit work until the command stops. Keep it private. **Ctrl+C** closes the server and its own forwards. Closing the tab leaves them running.

## Watch a conversation

1. Choose **Run in a sandbox** or select **Code** and send “Write Python to print the sum of the squares of integers 1 through 5. Use range(1,6).” Select **Python agent** to see the generated program, then **Python sandbox** to check the exit code and actual output. Expect `55`. Check the program yourself if the model makes a mistake.
2. Click **Console ↗** in the chat header or open [Conversations](http://localhost:4000/project/pam-chat/conversations). Keep the hostname `localhost` for Dex. Sign in as `reviewer@pam.local` with the password in the operator's private `.runtime/native/oidc/reviewer.json`. Select your chat. The visible page polls about once a second. Select a node to inspect its task and output, then **Follow latest** to resume tracking.
3. Select an agent. Open its **output.txt** link for the exact response in its output commit or **agent.json** for the structured record. The pipeline link opens its native DAG, and **Subjobs** selects the agent’s job. **Verify pipelines** lists the results for the turn. **Project DAG** shows all native pipelines and repositories.
4. Send a follow-up in **Team** mode. The Coordinator feeds two specialist pipelines, whose outputs feed the Assistant pipeline. Matching agent graphs reuse their pipelines with fresh jobs. **New chat** starts a separate graph. The [saved agents](console-agents.md) in `pam-agents` have separate histories and approval controls.

## When code runs

| Mode | Behavior |
| --- | --- |
| Code | A Python agent writes one program, the sandbox runs it and the assistant explains the result. |
| Auto | An explicit Python request takes the Code route. Otherwise a coordinator selects up to three specialists. |
| Team | A coordinator chooses two specialists. An explicit Python request also runs a program before the final answer. |
| Direct | The assistant answers without running code or calling specialists. Native publication still applies. |

In **Auto** or **Team**, begin with “Run Python”, “Execute Python”, “Use Python” or “Write and run Python” to request execution. In any execution mode you can supply one fenced Python block to run your program directly. For example, paste this whole message into **Auto**.

````text
Run Python
```python
print(sum(i*i for i in range(1, 6)))
```
````

Each run uses a fresh, non-root Python 3.12 container on Docker Desktop. It has a read-only root, 16 MiB of temporary storage, no network access, host mounts or cluster credentials. Limits include half a CPU, 128 MiB of memory, 32 processes, 10 seconds of execution and 16 KiB of combined output. Use the standard library and print results. The harness checks removal after the run. Containers share the Docker host kernel. Reserve this setup for a trusted local pilot.

Model calls run sequentially. The prompt limit is 4,000 characters. The model sees up to six recent completed exchanges, sometimes shortened. Llama has 15 minutes per turn for generation and sandbox execution. Other providers have five minutes. Publication can take longer.

The Python agent defaults to 4,096 tokens on Llama, 2,048 on Qwen and 512 on explicit providers. Override the budget with `./pam chat --code-tokens N` using an integer from 128 to 4,096. The model's context window, turn deadline and 16 KiB source limit still apply. A cut-off program stays in the conversation as a failed step. The harness never runs it or retries it automatically.

For parallel job simulations the Python agent gets guidance on reusing the same workload, scheduling jobs on the next free worker, and checking units and totals. Specify other assumptions in the prompt if needed. Inspect the sandbox's actual output to check that the model printed every requested result.

For a six-pipeline test, choose **Team** and start your prompt with “Run Python” followed by a description of the task. The coordinator selects two specialists, the Python agent writes the program, the sandbox runs it and the assistant reports the result. **Auto** routes an explicit Python request straight to the coding steps. Pasting a complete Python block skips code generation.

For a repeatable workload, paste [the 1,000-job benchmark](chat-benchmark.txt) into **Team**. On macOS, run `pbcopy < ops/chat-benchmark.txt` from the Agent Manager root. It includes the Python program, so this test uses five pipelines. Two specialists and the sandbox feed the assistant. Open the sandbox’s `output.txt` to check all six rows directly. The simulation assigns each job to the next free worker, counts failures after processing, and assumes enough memory for each job. It chooses the shortest runtime within 5% of single-worker cost. These are simulated costs and times.

## What Pachyderm verifies

Each answered turn creates one input commit in `pam-chat`. It triggers a native PPS job for each agent, including the coordinator, specialists, Python author, sandbox and assistant when present. The user message is the graph input. The verification step checks the jobs. Native pipeline names include the role, the first eight characters of the chat ID and a suffix derived from the full conversation ID, roles and edges. A different combination gets a separate graph so unrelated agents stay idle.

Local inference and isolated Python execution happen first. During publication, the host registers the pipelines in dependency order. Each receives its immediate parents’ PFS outputs. A join checks that all branches carry the same records. Each fixed transform writes its own `/output.txt` with the exact UTF-8 text, `/agent.json` with the structured record, `/agents.jsonl` for downstream processing and `/digest.txt` for verification. The shared records contain the whole set of agent results, visible to project readers. PFS also retains the source `/turn.json` in the input repository.

Jobs share a commit-set ID. The host verifies each pipeline name and revision, job state, direct provenance, output bytes and digests. To read a specific result with an authenticated client, use the full pipeline name and commit ID from Console.

```sh
pachctl get file "${PIPELINE}@${COMMIT}:/output.txt" --project pam-chat
```

A verified job confirms what the agent produced. Review the model’s conclusions and any sandbox exit code separately. Older `run-` pipelines retain their original aggregate files. To add per-agent links to one historical turn, use the following command from the Agent Manager root with the original full IDs. It verifies the existing PFS receipt. Add `--apply` to create native outputs from those records without rerunning inference or Python. Repeating the same import verifies the existing commits.

```sh
python3 -B -S ops/chat-pipelines.py --runtime "$PWD/.runtime" \
  --conversation "$CONVERSATION" --turn "$TURN" --commit "$ORIGINAL_COMMIT"
```

**Stop** cancels queued or active work before **Publishing**. Providers may bill for work already started. If publication is interrupted or uncertain, inspect the original input commit and job before trying again. A job may already exist while the input is still open. Interrupted turns are never replayed automatically. Restart the command after a pod replacement to reconnect and resume syncing pending Console updates.

## Prepare the pilot once

Use Python 3.11+, Docker Desktop on Apple silicon and the authenticated [local Agents installation](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot#add-the-agents-workspace). Check the `docker-desktop` context, `pam-e237-pilot` namespace and release. The launcher needs permission to inspect the deployment, pods and services and forward ports. It uses port 4000 for Console and opens a loopback forward if needed.

From the Agent Manager root, prepare the Mac server once. This needs the local Ollama `llama3.1:8b` Q4_K_M model file or the same GGUF passed via `--model-file`. The installer downloads llama.cpp b13723 for Apple silicon or accepts a local release archive with `--archive`. It verifies both SHA-256 checksums and stores a private copy under `.runtime/models/llama-3.1-8b` (about 5 GB). It refuses to overwrite an existing installation. Starting chat performs no downloads and requires no Ollama daemon.

```sh
python3 -B -S ops/prepare-chat-model.py --runtime "$PWD/.runtime"
```

Cache the pinned sandbox image locally. The harness never pulls it during a turn.

```sh
docker --context desktop-linux pull --platform linux/arm64 python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
```

**First installation only.** Keep the operator's pachd forward on 127.0.0.1 port 30650 active. The next command changes the cluster. It creates `pam-chat`, grants reviewer access, saves a 720-hour project writer credential under `.runtime/native/chat` and creates the `pam-chat-ingress` Secret. It refuses to overwrite existing resources. Inspect a partial installation before continuing.

```sh
python3 -B -S ops/chat-project.py --runtime "$PWD/.runtime"
```

From the fork root, build and load the current Console and Studio images and follow the Agents rollout instructions with this runtime. Review the dry run before applying `agents-rollout.py --apply`. The rollout replaces the Console pod and mounts the ingress key for Studio. Wait for active work to finish first. Keep the private runtime and the Studio volume. Stopping the launcher retains history, repositories, pipelines and jobs.

## Model and storage options

```sh
./pam chat --no-open --port 8740
./pam chat --local-only --model my-local-model --endpoint http://127.0.0.1:8000/v1/chat/completions
./pam chat --model gpt-6.3-astra
```

Run one command at a time. Custom endpoints must support Chat Completions text streams with final usage counts and the end marker. Use trusted HTTPS or literal loopback HTTP. Explicit providers receive `PAM_MODEL_API_KEY` as a bearer credential if set. Unset it for a local provider that needs no key. The built-in pilot model never receives it. The Astra shortcut requires a funded OpenAI API account and this variable. Providers receive prompts, recent context, specialist notes and excerpts of sandbox results. Charges may apply.

Use `--runtime` for an alternate operator runtime. Use an absolute, owner-only `--data-dir` for alternate history. By default, plaintext history lives under the selected runtime’s `chat` directory. Native history is bound to the verified cluster and deployment. After replacing the cluster, choose a fresh `--data-dir`. Native chat uses `native-conversations.sqlite3`. `--local-only` opens `conversations.sqlite3` without uploading old chats. Each model and endpoint has its own conversation list.
