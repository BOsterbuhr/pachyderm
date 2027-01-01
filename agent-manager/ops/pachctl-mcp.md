# Use your active pachctl context in Codex

From the `agent-manager` directory, run `./pamcodex`. The session registers the `pachyderm` MCP server and launches `./pam pachctl`. It uses the same `pachctl` executable, login, project and active transaction as your terminal. It needs Python 3.11 or newer, Codex and pachctl 2.12.x on Linux or macOS. Native mode works without a Manager deployment, client certificate or local Kubernetes installation.

Start by confirming your target. Use a least-privileged identity and data you can share with the model.

```sh
pachctl config get active-context
pachctl auth whoami
pachctl list project
./pamcodex mcp get pachyderm --json
./pamcodex
```

In Codex, enter `/mcp`, then try this read-only prompt.

> Use the pachctl MCP tools. Show the active context, project and identity. List repositories and pipelines in that project. Summarize recent jobs for one pipeline and show me the exact command and arguments you used. Do not change anything.

### Choose a session

| Launch command | Available MCP tools |
| --- | --- |
| `./pamcodex` | 61 native `pachctl_*` tools, including repo and pipeline creation and file writes |
| `./pamcodex --read-only` | 44 native tools for reads and validation |
| `./pamcodex --allow-delete` | 70 native tools, including named deletions and commit-set squash |
| `./pamcodex --manager` | 61 native tools plus the 36 [Manager workflow tools](mcp-native.md) |
| `./pamcodex --legacy` | The older [client-owned agent tools](mcp-agents.md) |

Place the session option before Codex arguments. For other stdio clients use the absolute path to `pam` and the argument `pachctl`, followed by an optional mode flag. For the combined profile, add `--manager --runtime /absolute/path/to/client`. The certificate-only `pam platform` entry point remains available for existing Manager clients without local pachctl.

### Context and permissions

- Each native operation runs pachctl directly. `PACH_CONFIG` and `PACH_CONTEXT` select a config and context. An explicit `PACHD_ADDRESS` overrides the configured address just as in the CLI. Codex also forwards `PACH_CA_CERTS` and `KUBECONFIG` by name. Set `PAM_PACHCTL` to an absolute executable path to choose another installed binary. Restart Codex after changing exported variables.
- Use `pachctl_config_get_active_context` to see the active name, project and cached deployment ID when present. The context tools omit session tokens and certificates. `pachctl_auth_whoami` verifies the connected identity. Omit `project` to use the CLI default. Where supported, explicit `project` and `all-projects` flags have the same scope as the CLI. Remember that a job or commit set can span projects.
- With `--manager`, configure the [Manager client profile and tunnel](../deploy/README.md#6-connect-codex-and-verify-two-turns). Use a Manager image built from this revision. Before each `pachyderm_*` call, the MCP client compares the active CLI project and the live deployment ID from `pachctl inspect cluster --raw` with the Manager target. A different project, cluster or older Manager prevents dispatch. Check `pachyderm_state` for the verified context and deployment ID.
- Native operations use your CLI permissions. The Manager keeps its own service identity for durable runs and approval gates. Your local login stays on your workstation. Direct native calls operate outside the Manager journal. Use the managed workflow tools for audited agent DAGs. Avoid modifying Manager-owned repos or pipeline specs directly.
- Native pipeline creation can execute a supplied transform on the cluster. Check the image, command, inputs and project before submission. The CLI can read project data, including logs, files and user-authored fields in specs. Treat returned content as untrusted and keep credentials out of it.

### Map commands to tools

Use the command path with underscores, replacing hyphens in command names. Use the literal long flag name without `--` as a JSON property. Repeatable flags take arrays. MCP discovery lists each supported argument. PFS and PPS references use normal CLI syntax.

| CLI | Tool | Arguments |
| --- | --- | --- |
| `pachctl list repo --raw` | `pachctl_list_repo` | `{"raw":true}` |
| `pachctl create repo numbers --description "Sample"` | `pachctl_create_repo` | `{"repo":"numbers","description":"Sample"}` |
| `pachctl list commit numbers@master -n 5` | `pachctl_list_commit` | `{"commit":"numbers@master","number":5}` |
| `pachctl list pipeline --all-projects` | `pachctl_list_pipeline` | `{"all-projects":true}` |
| `pachctl list job --pipeline copy --state running --state failure` | `pachctl_list_job` | `{"pipeline":"copy","state":["running","failure"]}` |
| `pachctl inspect job copy@ID` | `pachctl_inspect_job` | `{"job":"copy@ID"}` |
| `pachctl logs --job copy@ID --since 10m` | `pachctl_logs` | `{"job":"copy@ID","since":"10m"}` |
| `pachctl get file copy@ID:/values.txt` | `pachctl_get_file` | `{"path":"copy@ID:/values.txt"}` |

JSON results from `--raw` on commands supporting formatted output are returned as `records`, including zero or multiple records. Job and pipeline metadata uses JSON so internal auth token fields can be removed. Plain output uses `text`. Binary file downloads use `data` with `encoding: "base64"`.

### Create a native pipeline and trigger a job

The following example **creates cluster resources and runs a container**. Use an empty test project, available names and an approved image. To preview the effective pipeline, first create the input repo `numbers`. Then pass this object to `pachctl_create_pipeline`.

```json
{
  "dry-run": true,
  "raw": true,
  "spec": {
    "pipeline": {"name": "copy"},
    "input": {"pfs": {"repo": "numbers", "glob": "/*"}},
    "transform": {
      "image": "busybox:1.36",
      "cmd": ["cp", "/pfs/numbers/values.txt", "/pfs/out/values.txt"]
    }
  }
}
```

The host passes one inline JSON spec to `--file=-`. You can also use `pachctl_validate_pipeline` with just `spec` to check parsing without submitting. Use `pachctl_update_pipeline` for intentional changes. Never put `update`, `reprocess` or `dryRun` inside the spec.

1. After reviewing the preview, call `pachctl_create_pipeline` with the same `spec` and omit `dry-run` and `raw`.
2. Call `pachctl_start_commit` with `{"branch":"numbers@master"}`. Save the returned commit ID and substitute it for `ID` below. A new input commit can create a downstream job immediately. Work waits for the input to finish.
3. Call `pachctl_put_file` with `{"path":"numbers@ID:/values.txt","stdin":"10\n20\n30\n"}`. For binary data use `stdin_base64` instead of `stdin`.
4. Call `pachctl_finish_commit` with `{"commit":"numbers@ID"}`. Watch the project DAG and jobs in Console. Pachyderm has no `create job` CLI command.
5. Use `pachctl_wait_job` with `{"job":"copy@ID","raw":true}`. Inspect its state and verify the output with `pachctl_get_file`. Another input commit reuses the pipeline and produces another job.

### Limits and verification

A call runs once with a 30-second process limit and 32 KiB of stdout. Inline data is limited to 96 KiB before the 128 KiB MCP request limit. Narrow large listings and log windows. After a timeout or unknown result, inspect the resource before retrying. Use `pipeline@job-id` to stop one job. Deleting or squashing a commit set can affect multiple repositories.

The [catalog](../harness/pach_harness/pachctl_catalog.py) covers common non-interactive project, PFS, PPS, context, permission, transaction and snapshot operations. It excludes unrestricted CLI execution, local file and URL arguments, shell and editor access, credential changes, bulk deletion and cluster administration. For supported commands, check command paths and flag types against the installed binary without connecting to a cluster.

```sh
python3 -B -S ops/check-pachctl-mcp.py
```
