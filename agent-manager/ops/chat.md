# Browser chat and live agent DAGs

From the Agent Manager root on the [prepared pilot](#prepare-the-pilot-once), run

```sh
./pam chat
```

The launcher uses `python3` if it is Python 3.11 or newer. Otherwise it checks versioned Python commands on your path, then the latest installed Python 3 in pyenv. It leaves your shell’s Python selection unchanged.

This opens a private chat tab and connects to local Qwen. **Use synthetic data.** Readers with project listing and repository read access on `pam-chat` can see messages, agent responses, code and results as they arrive, including failed or cancelled work. Completed answers automatically trigger native publication. For a chat without Console or PFS publication, use `./pam chat --local-only`.

Keep the terminal open. If the browser does not appear, open the link printed there. Anyone on this machine with the link can read the selected model's history and submit work until the command stops. Keep it private. **Ctrl+C** closes the server and its own forwards. Closing the tab leaves them running.

## Watch a conversation

1. Choose **Run in a sandbox** or select **Code** and send “Write Python to print the sum of the squares of integers 1 through 5. Use range(1,6).” Select **Python agent** to see the generated program, then **Python sandbox** to check the exit code and actual output. Expect `55`. Check the program yourself if the model makes a mistake.
2. Click **Console ↗** in the chat header or open [Conversations](http://localhost:4000/project/pam-chat/conversations). Keep the hostname `localhost` for Dex. Sign in as `reviewer@pam.local` with the password in the operator's private `.runtime/native/oidc/reviewer.json`. Select your chat. The visible page polls about once a second. Select a node to inspect its task and output, then **Follow latest** to resume tracking.
3. Select **Native pipeline** and follow the pipeline, job and file links. **Project DAG** shows the underlying repositories and pipelines. For an agent graph in the chat tab, use **Agent DAG** and **Follow live**.
4. Send a follow-up in **Team** mode. Two specialist branches feed one answer. A new job uses the same pipeline. **New chat** starts a separate graph and gets its own pipeline on first publication. The [saved agents](console-agents.md) in `pam-agents` have separate histories and approval controls.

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

Model calls run sequentially. The prompt limit is 4,000 characters. The model sees up to six recent completed exchanges, sometimes shortened. Generation has a five-minute budget. Publication can take longer.

## What Pachyderm verifies

The host creates an input repo `in-<id>` and an autoscaling pipeline `run-<id>` using the first 16 characters of the conversation ID. For each answer it writes a new PFS commit containing `/turn.json`. A fixed PPS transform copies that file, calculates its SHA-256 digest and records line, word and byte counts. Python runs only in the separate sandbox. The host checks the job, pipeline revision, input and output bytes, provenance and digest. A verified job establishes which turn was processed. Check the sandbox exit code and the model's conclusions separately.

**Stop** cancels queued or active work before **Publishing**. Providers may bill for work already started. If publication is interrupted or uncertain, inspect the original input commit and job before trying again. A job may already exist while the input is still open. Interrupted turns are never replayed automatically. Restart the command after a pod replacement to reconnect and resume syncing pending Console updates.

## Prepare the pilot once

Use Python 3.11+, Docker Desktop on Apple silicon and the authenticated [local Agents installation](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot#add-the-agents-workspace). Check the `docker-desktop` context, `pam-e237-pilot` namespace and release. The launcher needs permission to inspect the deployment, pods and services and forward ports. It uses port 4000 for Console and opens a loopback forward if needed.

From the Agent Manager root, cache the pinned sandbox image locally. The harness never pulls it during a turn.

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

Use `--runtime` for an alternate operator runtime. Use an absolute, owner-only `--data-dir` for alternate history. By default, plaintext history lives under the selected runtime’s `chat` directory. Native history is bound to the verified cluster and deployment. After replacing the cluster, choose a fresh `--data-dir`. Native chat uses `native-conversations.sqlite3`. `--local-only` opens the earlier `conversations.sqlite3` without uploading old chats. It still uses the pilot for Qwen unless you supply another provider. Each model and endpoint has its own conversation list.
