# Browser chat and live agent DAGs

From the Agent Manager root on the [prepared pilot](#prepare-the-pilot-once), run

```sh
./pam chat
```

The launcher uses `python3` if it is Python 3.11 or newer. Otherwise it checks versioned Python commands on your path, then the latest installed Python 3 in pyenv. It leaves your shell’s Python selection unchanged.

This opens [New chat in Console](http://localhost:4000/project/pam-chat/conversations?new) using Llama 3.1 8B Instruct on your Mac. The conversation list, chat composer, live graph and selected agent output share one page. By default, each chat keeps one native Pachyderm DAG. After routing, each message creates one new input commit that starts work on that DAG. **Use synthetic data.** Readers with project listing and repository read access on `pam-chat` can see messages, agent responses, code and results as they arrive, including failed or cancelled work. For a chat without Console, PFS or PPS workers, use `./pam chat --local-only`.

The launcher starts a private llama.cpp process on loopback with an ephemeral key, one CPU inference slot and an 8,192-token context. It stops the server when you quit. The model runs on the Mac, the sandbox runs in Docker and Pachyderm owns the pipelines. The separate saved-agent service in Console keeps its own model configuration. To reopen older Qwen chats, start `./pam chat --model qwen-local`. Both models' published conversations remain visible in Console.

Keep the terminal open. If the browser does not appear, open the link printed there. The authorized reviewer can send and stop turns while the harness is connected. The Mac pulls requests through its existing authenticated tunnel. The Console pod has no access to the Docker socket or the Mac's model credentials. When the local process stops, the history stays readable. Relaunch the command to send more messages. **Ctrl+C** closes the server and its own forwards. Closing the tab leaves them running.

## Watch a conversation

1. Sign in to [Conversations](http://localhost:4000/project/pam-chat/conversations) as `reviewer@pam.local` using the password in the operator's private `.runtime/native/oidc/reviewer.json`. Keep the hostname `localhost` for Dex. Select **New chat** or continue a chat that belongs to the connected model.
2. Select **Code** and send “Write Python to print the sum of the squares of integers 1 through 5. Use range(1,6).” Select **Python agent** to see the generated program, then **Python sandbox** to check the exit code and actual output. Expect `55`. Select **Follow latest** to resume tracking.
3. Select an agent. Open its **output.txt** link for the exact response in its output commit or **agent.json** for the structured record. The pipeline link opens its native DAG, and **Subjobs** selects the agent’s job. **Verify pipelines** lists the results for the turn. **Project DAG** shows all native pipelines and repositories.
4. In the same chat, choose **Team** and send “Review the program and suggest two edge cases.” Watch the Coordinator and two specialists join the DAG. Compare the Assistant’s output commits for the two messages. They share a pipeline name and have different commit IDs. The Python pipelines forward the second message without running code.
5. Choose **Direct** and ask “Summarize your findings in one sentence.” Only the Assistant calls the model. **New chat** starts a separate DAG. The [saved agents](console-agents.md) in `pam-agents` have separate histories and approval controls.

## When code runs

| Mode | Behavior |
| --- | --- |
| Code | A Python agent writes one program, the sandbox runs it and the assistant explains the result. |
| Auto | An explicit Python request takes the Code route. Otherwise the harness selects up to three specialists with the model. |
| Team | The harness selects two specialists with the model. An explicit Python request also runs a program before the final answer. |
| Direct | The assistant answers without running code or calling specialists. The turn still gets its own commit in native mode. |

In **Auto** or **Team**, begin with “Run Python”, “Execute Python”, “Use Python” or “Write and run Python” to request execution. In any execution mode you can supply one fenced Python block to run your program directly. For example, paste this whole message into **Auto**.

````text
Run Python
```python
print(sum(i*i for i in range(1, 6)))
```
````

Each Python program runs in a fresh, non-root Python 3.12 container on Docker Desktop. It has a read-only root, 16 MiB of temporary storage, no network access, host mounts or cluster credentials. Limits include half a CPU, 128 MiB of memory, 32 processes, 10 seconds of execution and 16 KiB of combined output. Use the standard library and print results. The harness checks removal after the run. Containers share the Docker host kernel. Reserve this setup for a trusted local pilot.

Model calls run sequentially. The prompt limit is 4,000 characters. The model sees up to six recent completed exchanges, sometimes shortened. Llama has 15 minutes per turn. Other providers have five minutes. The deadline includes waiting for PPS workers, model generation and sandbox execution.

The Python agent defaults to 4,096 tokens on Llama, 2,048 on Qwen and 512 on explicit providers. Override the budget with `./pam chat --code-tokens N` using an integer from 128 to 4,096. The model's context window, turn deadline and 16 KiB source limit still apply. A cut-off program stays in the conversation as a failed step. The harness never runs it or retries it automatically.

For parallel job simulations the Python agent gets guidance on reusing the same workload, scheduling jobs on the next free worker, and checking units and totals. Specify other assumptions in the prompt if needed. Inspect the sandbox's actual output to check that the model printed every requested result.

For a test with **six active agents**, choose **Team** and send the prompt below without a Python code block. Watch the Coordinator, two specialists, Python agent, Python sandbox and Assistant. **Auto** routes an explicit Python request straight to the coding steps.

> Run Python to simulate 1,000 jobs with random durations of 1 to 120 seconds using seed 42. Use the same jobs for 1, 2, 4, 8, 16 and 32 workers. Assign each job to the next available worker. Print elapsed seconds and total cost at $0.10 per worker-hour for each configuration. Recommend the fastest configuration within 5% of single-worker cost using the actual results.

For a repeatable workload, paste [the 1,000-job benchmark](chat-benchmark.txt) into **Team**. On macOS, run `pbcopy < ops/chat-benchmark.txt` from the Agent Manager root. It includes the Python program, so five agents run and code generation is skipped. Open the sandbox’s `output.txt` to check all six rows directly. The simulation assigns each job to the next free worker, counts failures after processing, and assumes enough memory for each job. It chooses the shortest runtime within 5% of single-worker cost. These are simulated costs and times.

## How one chat grows

The chat ID determines the repository and pipeline names in `pam-chat`. The first eight characters and the next twelve form a stable suffix shared by every role. For example, a chat ID starting with `0123456789abcdef0123` uses input repository `in-01234567-89abcdef0123` and Assistant pipeline `assistant-01234567-89abcdef0123`. Open the input repository’s commit history to follow the conversation.

1. **Select roles.** Team and non-code Auto turns make an extra structured model call before submission to choose specialists. This can incur provider charges even if submission later fails. The harness adds missing pipelines and updates the inputs of affected downstream pipelines. Existing roles keep their names and commit histories.
2. **Submit the message.** The host writes `/turn.json` to a single new input commit with the prompt, recent context and active roles. Finishing that commit triggers PPS. A pipeline update can also create maintenance jobs against an older input. These jobs cannot request another model call for that message.
3. **Run active agents.** Each long-running worker reads its upstream commits. When inputs are ready, the host checks the conversation, role, commit and upstream records. Only then does the agent run. The Coordinator plans tasks for the chosen specialists, whose results flow to later steps. If an installed role has no work this turn, it forwards `/turn.json` without calling the model or executing code.
4. **Return the answer.** Active roles add their result to `/turn.json` and finish their output commit, triggering the next layer. The Assistant receives the accumulated results and answers the user.

The PPS worker runs a fixed adapter. For each active model step, the Mac starts a fresh offline Docker container that validates the messages and requests one inference over standard input and output. The host checks that request and calls the configured model. The container receives the answer as data and the host verifies the returned text. A separate disposable sandbox runs Python programs. Neither sandbox gets model keys, cluster credentials, network access or host mounts. Chat history persists in commits and the local store. Temporary files disappear with each sandbox.

**Plan for cluster capacity.** The first six live agent pipelines across `pam-chat` keep dedicated workers running between messages. Further roles keep their own persistent pipelines and use PPS autoscaling. Their pods start when inputs are ready and return to standby when idle. This leaves room for follow-up chats on the single Docker Desktop worker. Check capacity on `desktop-worker` if a turn stalls. A new input edge may replace a worker pod while preserving its pipeline.

## What Pachyderm verifies

For each active role, inspect the output commit for that specific message. A pass-through job writes only `/turn.json`.

| File | Contents |
| --- | --- |
| `/output.txt` | The agent’s exact recorded UTF-8 text |
| `/agent.json` | The structured record for this step |
| `/turn.json` | The input message, verified upstream results and this role’s result |
| `/digest.txt` | SHA-256 digests of the other three files |

Jobs share a commit-set ID. The host verifies each pipeline name and revision, job state, direct provenance, output bytes and digests. To read a specific result with an authenticated client, use the full pipeline name and commit ID from Console.

```sh
pachctl get file "${PIPELINE}@${COMMIT}:/output.txt" --project pam-chat
```

A verified job confirms what the agent produced. Review the model’s conclusions and any sandbox exit code separately.

**Stop** cancels queued or active work before **Publishing**, the final verification stage. Cancellation of outstanding PPS jobs is best effort. Existing commits remain visible, and providers may bill for work already started. The harness never retries a submitted turn automatically. After an interruption, inspect the original input commit and jobs in Console before sending another message. If the input is still open or jobs are still running, the harness can block further submissions. Restart the command after a pod replacement to reconnect and resume syncing pending Console updates.

### Earlier chats

Historical turns keep their original pipelines and links. Sending a new message in one of those chats starts its persistent DAG. Earlier commits stay in the old graphs.

Older `run-` pipelines retain their original aggregate files. To add per-agent links to one historical turn, use the following command from the Agent Manager root with the original full IDs. It verifies the existing PFS receipt. Add `--apply` to create native outputs from those records without rerunning inference or Python. Repeating the same import verifies the existing commits.

```sh
python3 -B -S ops/chat-pipelines.py --runtime "$PWD/.runtime" \
  --conversation "$CONVERSATION" --turn "$TURN" --commit "$ORIGINAL_COMMIT"
```

## Prepare the pilot once

Use Python 3.11+, Docker Desktop on Apple silicon and the authenticated [local Agents installation](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot#add-the-agents-workspace). Check the `docker-desktop` context, `pam-e237-pilot` namespace and release. The launcher needs permission to inspect the deployment, pods and services and forward ports. It uses port 4000 for Console and opens a loopback forward if needed.

From the Agent Manager root, prepare the Mac server once. This needs the local Ollama `llama3.1:8b` Q4_K_M model file or the same GGUF passed via `--model-file`. The installer downloads llama.cpp b13723 for Apple silicon or accepts a local release archive with `--archive`. It verifies both SHA-256 checksums and stores a private copy under `.runtime/models/llama-3.1-8b` (about 5 GB). It refuses to overwrite an existing installation. Starting chat performs no downloads and requires no Ollama daemon.

```sh
python3 -B -S ops/prepare-chat-model.py --runtime "$PWD/.runtime"
```

Cache the pinned sandbox image locally, including for native Direct mode. The Docker sandbox requires a local copy. Kubernetes also needs access to the pinned worker image on `desktop-worker`.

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
./pam chat --no-open
./pam chat --local-only --port 8740
./pam chat --local-only --model my-local-model --endpoint http://127.0.0.1:8000/v1/chat/completions
./pam chat --model gpt-6.3-astra
```

Run one command at a time. The two built-in local profiles use Console for native chat. Explicit endpoints, external providers and `--local-only` use the separate private loopback browser page. Keep that private link to yourself. Anyone with it on this machine can submit work while the command runs. Custom endpoints must support Chat Completions text streams with final usage counts and the end marker. Use trusted HTTPS or literal loopback HTTP. Explicit providers receive `PAM_MODEL_API_KEY` as a bearer credential if set. Unset it for a local provider that needs no key. The built-in pilot model never receives it. The Astra shortcut requires a funded OpenAI API account and this variable. Providers receive prompts, recent context, specialist notes and excerpts of sandbox results. Charges may apply.

Use `--runtime` for an alternate operator runtime. Use an absolute, owner-only `--data-dir` for alternate history. By default, plaintext history lives under the selected runtime’s `chat` directory. Native history is bound to the verified cluster and deployment. After replacing the cluster, choose a fresh `--data-dir`. Native chat uses `native-conversations.sqlite3`. `--local-only` opens `conversations.sqlite3` without uploading old chats. Each model and endpoint has its own conversation list.
