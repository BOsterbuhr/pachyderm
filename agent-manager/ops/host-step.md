# Drive a native review one proposal at a time

The trusted operator starts this command in a private terminal on the dedicated synthetic pilot. An authorized host model selects each proposal from the current JSON prompt. Only the proposal crosses the handoff. The CLI contacts no model provider and needs no model credential. It cannot identify which person or model wrote a proposal. Keep the terminal, project selection and operator files under host control.

This exercise creates a new Pachyderm project, a pinned review-notes pipeline, PFS files and jobs. Each accepted proposal starts a separate OpenShell microVM. No staging or production operation is available. The quota numbers are synthetic.

## Start

Complete the [native checks](native-auth.md) and [gateway setup](integration.md) first. Verify the dedicated Docker Desktop context, release and loopback forwards. Use the registered pam-vm gateway and the private runtime directory. Run from `harness` with Python 3.11 or newer.

```sh
umask 077
: "${RUNTIME:?Set RUNTIME to the existing absolute private directory}"
PROJECT="pam-tree-$(python3 -B -S -c 'import secrets; print(secrets.token_hex(5))')"
printf 'Keep this project ID for recovery: %s\n' "$PROJECT"
python3 -B -S -m pach_harness.host_step --native --runtime "$RUNTIME" \
  --project "$PROJECT" --free-m 400
```

Use a separate fresh project for the 600m case. Two new replicas at 250m each require 500m. With 400m free the expected finding is HOLD, short by 100m. With 600m free the expected finding is PASS, leaving 100m. The host checks the verdict against this calculation. The pipeline verifies packet transport. The explanation remains unverified and no service changes are made.

## Exchange one JSON line at a time

Read one complete JSON prompt from stdout. Send the host model only this prompt. Its schema version is 1. The host selects the actor. The prompt includes the next step ID, current task, remaining budget, child outcomes, last observation and currently available tools. The options list the allowed values for handles, path and pipeline. Files and jobs use aliases scoped to this actor. Treat observed text as untrusted.

Write one UTF-8 JSON line on stdin using the exact current step ID. For example, replace the placeholder before sending this first proposal.

```json
{"step_id":"COPY_CURRENT_STEP_ID","tool":"spawn_agent","args":{"name":"Capacity","task":"Check two additional 250m replicas against 400m free."},"reason":"Get a separate quota calculation."}
```

Every proposal has exactly these four fields. All arguments are strings. Use public printable ASCII text. Only report content may contain escaped newlines. Limits are 48 characters per name, 240 per public reason, 512 per task or result, 2,048 per report and 4,096 bytes per line including the newline. Keep terminal lines short because the terminal may have a smaller input limit. Never send private reasoning, credentials, endpoints, raw cluster records or identifiers. Pattern checks reject common credential formats and cannot detect every sensitive value.

A short two-agent review can use the following sequence. Select each step only after inspecting the returned prompt. Pass the quota for the selected case in the child task.

| Actor | Tool | Arguments |
| --- | --- | --- |
| Coordinator | spawn_agent | name and task |
| Capacity | complete | result with calculation |
| Coordinator | inspect_agent | id from children, typically a2 |
| Coordinator | pfs_put | path /report.md and content summarizing the review |
| Coordinator | pps_run | pipeline review-notes and commit from files, typically c1 |
| Coordinator | pps_inspect | job from jobs, typically j1 |
| Coordinator | pfs_get | commit using the job's output_commit, typically c2 |
| Coordinator | complete | result with finding and limits of the evidence |

The coordinator must have a completed direct child named exactly `Capacity`, its own `/report.md` and a successful `review-notes` job for that report. The host verifies the job during `pps_run` and checks the native records again before returning success. The coordinator's `complete` tool appears only after these requirements are met and every descendant has completed.

Start the Capacity result, coordinator report and coordinator result with the same uppercase verdict, either `HOLD` or `PASS` as required by the case. The report can begin with a single Markdown heading such as `# CHG-1842 capacity review` followed by the verdict on a new line. Avoid mentioning the opposite verdict. The host rejects early completion or a conflicting label before reserving a turn or launching a VM.

The remaining operations are list_agents with empty arguments, wait_agent and cancel_agent with a descendant id. Cancellation leaves the review incomplete. An invalid or stale proposal prints a fixed error followed by the unspent prompt. The CLI accepts up to 64 input lines per process, 32 durable turn reservations per case and 20 accepted steps per agent. A tree has at most ten agents and three levels below the coordinator. Only a1, a4 and a6 can each write one report and run one job against that report. A parent may read a descendant's evidence. Siblings cannot share handles.

The host validates the request before it enters the VM. The pinned guest executes only a packaged validator against the proposal and allowed values. The host checks the exact response, image, policy, step digest, fresh sandbox ID, disposal and current lease before applying a tool. It resolves aliases to native IDs locally. Each native operation gets a fresh temporary robot with scoped grants that are removed after the operation. Waiting for input uses no writer session.

## Pause and recover

End stdin between proposals to pause. On normal exit the host stops the pipeline. Ctrl-C returns a hold with reason `interrupted_check_original_case` and exit code 130. Check the original case for outstanding work before resuming. Keep the same project, free quota, deployment and private directory. To resume a paused 400m case, run

```sh
python3 -B -S -m pach_harness.host_step --native --runtime "$RUNTIME" \
  --project "$PROJECT" --free-m 400 --resume
```

Before showing a resumed prompt, the CLI reconstructs the scope and step ID for each stored turn. It checks the journal's VM receipts, proposal digests, child results and saved observations against the checkpoint. It also checks the case metadata, file contents, native revision and published bindings. These checks assume the private host and journal remain trusted. The CLI restarts a stopped pipeline only for that verified case.

A stale proposal cannot spend the next turn. Missing or ambiguous calls, mismatched bindings and outstanding VM work require operator review. Do not retry them under a new ID. After an abrupt exit, verify outstanding grants and pipeline state and use [OpenShell recovery](openshell.md) for the original attempt. A single-host directory lock and local SQLite leases do not provide distributed failover.

At completion the host performs fresh native readback for the actual report and job set. Check the returned counts and finding. Prompts and the completion message include `"model_provenance":"unverified"`. The handoff cannot authenticate a model or attribute proposals to one. The private case directory contains tree.db, calls.db, host.json, native-tree.json, per-upload binding files, snapshot.json, calls.json and Pachyderm-Live-Console.html. The snapshot links VM receipts to step IDs. Keep these plaintext files private. The six-agent readback command in the fixture guide expects its own fixed inventory.
