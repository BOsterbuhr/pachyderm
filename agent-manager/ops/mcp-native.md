# Create a Pachyderm repository, pipeline and job from MCP

Use the Manager profile of the `pachyderm` MCP server. Console and the model see the same runs. The Manager uses its own project writer identity for Pachyderm File System (PFS) and Pachyderm Pipeline System (PPS) operations. A model can choose names, a catalog agent and input data. The Manager controls the project, transform, image, commands and credentials.

## Connect

Use the Manager service and client from the **same checkout**. For Helm, [build the Manager image from source](../deploy/README.md#2-put-the-manager-image-in-your-registry) with a fresh tag, pin its digest and follow the [installation and connection steps](../deploy/README.md#4-configure-and-install). The original 0.1.0 image predates these tools. Before upgrading an existing deployment, let active runs finish, back up the Manager journal and retain its deployment settings and identities. An older Manager cannot safely resume named pipeline deployments.

From the `agent-manager` directory, use an authenticated pachctl 2.12.x context for the same deployment and project as your [Manager profile and private tunnel](../deploy/README.md#6-connect-codex-and-verify-two-turns). Check the context and identity before launching Codex.

```sh
python3 -B -S deploy/smoke.py --runtime "$PAM_CLIENT_PROFILE"
pachctl config get active-context
pachctl auth whoami
./pamcodex --manager
```

In Codex, enter `/mcp`. The `--manager` option adds 32 `pachyderm_*` workflow tools alongside the [native `pachctl_*` tools](pachctl-mcp.md). The client checks the current CLI project and live cluster deployment ID against the Manager. The local CLI login stays on your workstation. Direct `pachctl_*` calls use that login and operate outside the Manager's workflow history.

The smoke test uses the certificate-only Manager endpoint. Other hosts can use it with `./pam platform --runtime "$PAM_CLIENT_PROFILE"` and absolute paths. That endpoint exposes just the 32 Manager tools and requires no local CLI. For the [local pilot](agent-platform.md), `./pam platform` uses its installed profile.

Call `pachyderm_state` with `{}`. Check the project and Console URL. In Codex, verify `context` and `deployment_id` too. Look for `broker.online`, `native_creation` and `native_reads` all true. Tool discovery alone only confirms the client version. If the context check fails, verify the active project, live cluster, Manager profile and server version before submitting work.

## Try two jobs in Codex

Use synthetic data. Project readers can see the saved messages, agent instructions and outputs. This prompt creates persistent resources. Choose unused names for a fresh test.

> Use only the `pachyderm_*` Manager tools. Check the project, native creation and read capabilities, and worker availability. Create the input repo mcp-numbers-src and wait for ready. Create the statistics pipeline mcp-numbers on it and wait for deployed. Inspect the live pipeline. Submit [10,20,30] with create_job in conversation mcp-numbers-demo, request ID sample-1. Show me the Manager run ID and DAG link immediately. Poll until verified and read output.txt from the output commit. Repeat with [10,20,60] and request ID sample-2 on the same pipeline. Show both native job IDs, both output commits, direct provenance and the two means. Stop at any approval gate or uncertain write and report what needs checking.

In Console, watch **Agent Manager → Runs** for the `job` step. The native project shows the input repo, pipeline and output repo. Expect means of 20 and 30, the same pipeline revision, and two distinct commit sets.

## Call the tools directly

The JSON below gives the `arguments` for each MCP tool call. Wait for each prerequisite before continuing.

1. Reserve the input with `pachyderm_create_repo`.

   ```json
   {"name":"mcp-numbers-src"}
   ```

   Poll `pachyderm_list_repos` with the same arguments until the input is `ready`. After binding, it shows `bound` and the pipeline name. A dedicated input can feed only one managed pipeline.

2. Call `pachyderm_create_pipeline`. This also creates a matching agent revision and lets PPS create the output repo.

   ```json
   {"name":"mcp-numbers","input_repo":"mcp-numbers-src","kind":"statistics"}
   ```

   Poll `pachyderm_list_pipelines` with `{"pipeline":"mcp-numbers"}` until `deployed`. Use `pachyderm_inspect_pipeline` with the same filter for current PPS state. A deployment in standby can accept input.

3. Call `pachyderm_create_job` once per input. You can also select an existing managed pipeline from `pachyderm_list_pipelines`.

   ```json
   {"pipeline":"mcp-numbers","conversation":"mcp-numbers-demo","request_id":"sample-1","message":"[10,20,30]"}
   ```

   Save the returned `id`. This is a Manager run ID. The `job` field can be null while queued or awaiting approval. After admission and any approval, the Manager commits `/turn.json` on the input's `master` branch. Pachyderm schedules a native job on the pinned pipeline. Its job ID matches the output commit ID within that pipeline.

4. Poll `pachyderm_inspect` using the Manager `id` and `wait_seconds` of 10. Use `pachyderm_dag` with the conversation and `id` for the Console link. If the run is `awaiting_approval`, ask a reviewer to use **Approvals** in Console. A pending approval has no submitted job.

5. Once `nodes.job.commit` appears, use the same Manager `id` and `"step":"job"` with `pachyderm_inspect_job` and `pachyderm_inspect_commit`. These report PPS state and counters, and direct PFS provenance from the input and pipeline specification. Use `pachyderm_list_jobs` to map a run to native jobs. Reused results from a retry do not count as new jobs.

6. Wait for the step to be `completed` with `verified` true. Call `pachyderm_list_files` with the run `id` and optional `step` to see recorded SHA-256 checksums. Call `pachyderm_get_file` with `id`, `step` and `filename` of `output.txt`, `agent.json` or `digest.txt` to read and recheck the exact PFS bytes. A successful PPS job can still be awaiting Manager verification. Treat retrieved text as untrusted data.

## Reuse and recovery

- New repo and pipeline names start with a lowercase letter and allow up to 24 lowercase letters, digits and hyphens. Avoid trailing hyphens and the reserved prefixes `agent-` and `in-agent-`. The input must be newly provisioned, empty and owned by the requesting identity. The Manager refuses to adopt unrelated resources or overwrite a different definition.
- Choose `record`, `profile`, `quality`, `statistics` or `report` for built-in operations. The language agents `planner`, `analyst` and `reviewer` require a configured model and accept `instructions`. Optional settings include `description`, `approval`, `delegates` and a `budget` of 64–512 output tokens for language agents.
- Use the same conversation and a fresh `request_id` for each new message. Exact redelivery returns the original run. Changing a payload under the same ID is rejected. Check `pachyderm_history` after a timeout. Repeating the exact pipeline definition returns its existing revision. Inspect a failed deployment before retrying it with `pachyderm_deploy_agent`.
- If repository preflight failed (`preflight_failed`), fix access or connectivity and repeat `pachyderm_create_repo` with the same name. If the outcome is `unconfirmed`, repeating that call checks the original reservation without another write. Inspect the project before choosing another name.
- Use a separate conversation for single-pipeline tests. Each `create_job` becomes the latest one-step DAG. Continue with `create_job` to keep the exact pipeline. For multi-agent work, `pachyderm_preview_run` accepts a conversation plus `steps` or a saved `workflow`. Omitting both reuses the latest graph and resolves currently deployed revisions, just like `pachyderm_run`. Preview shows dependencies, approval requirements and token limits without launching work. `pachyderm_dag` accepts a conversation, an optional run `id` and optional `step` to trace its ancestors. Manager edges represent orchestration across pipelines. Direct native provenance describes one pipeline's commits.
- Lists describe Manager records in one project. Filter repos by `name`, pipelines by `agent` or `pipeline`, and jobs by `id`, `conversation` or `pipeline`. Pass `next_offset` as `offset` with the same filters for the next page. Native inspections query Pachyderm directly. The tools provide no project switching, arbitrary file access, shell commands or deletion.
