# Test the local Agent Manager

[Configure a remote model in Console](model-chat.md) and follow its native conversation pipelines under **Agent Manager → Model chat**.

For an empty installation, follow [Set up Agent Manager on a second cluster](separate-cluster.md). It includes the fresh Console configuration and a prompt that creates the six-step workflow. The saved workflow below belongs to the existing pilot.

Use [Agent Manager](http://localhost:4000/manager/) in the Docker Desktop pilot. Console and MCP share a registry, scheduler, audit history and approval queue in the authenticated `pam-chat` project.

Open [Agent Manager](http://localhost:4000/manager/), select **Sign in to Console** and use `reviewer@pam.local`. From the standalone Agent Manager checkout, copy the test password locally with `jq -j .password .runtime/native/oidc/reviewer.json | pbcopy`. Clear the clipboard after pasting. After a successful sign-in, the same tab returns to your Manager page. The local Console also has an **Agent Manager** link in the lower right on project and lineage pages. Use `localhost` on port 4000 for this local issuer. Keep all messages, agent instructions, memory and files synthetic. Project readers can see saved inputs and results.

If you see **Sign in again** after reinstalling the cluster, select it to replace the expired browser session. **Switch Console account** signs out the other Console identity in this browser. Both actions use the local Console login. If verification is temporarily unavailable, choose **Reconnect** once the service is ready. Keep credentials out of chat.

## First run

1. Select **Overview → New run**, choose **Example · Data review** under **Run with**, then select **Start run**. The five-step data review records JSON, profiles the rows, calculates statistics, checks quality and joins the results into a report.
2. Watch the run diagram. Select a step to see the agent revision, attempt, job, logs, VM receipt and committed files. The page polls for transitions. Output becomes available once the manager verifies the job, input provenance, revision, files and checksums.
3. Select **Follow up**. Keep the conversation and **Reuse the latest conversation DAG**. Change the message and start the next run. Each invoked agent receives a fresh input commit. The earlier results remain available in **Conversations**. To change the graph, save a new workflow and select it for that conversation. Future turns inherit the latest graph.
4. For the installed six-step sample, choose **New run**, select the saved **sales-review** workflow and paste the example below. When five steps are verified, open **Approvals**, inspect the inputs and select **Approve step** to run the Llama reviewer. Check the mean and range in its output.

```json
[{"region":"west","amount":10},{"region":"east","amount":30},{"region":"east","amount":20}]
```

To create an agent, open **Agents → Create agent**, name it, select a capability and set the delegation policy. For a planner, analyst or reviewer, set instructions and a completion limit from 64 to 512 tokens. Enable approval to pause before each use. Choose **Save draft → Deploy**. Use **Workflows** to give the agent up to four parent steps. A workflow has up to 12 steps. Conditions include success, failure, always and a literal match on verified parent text. Names start with a lowercase letter and accept up to 24 lowercase letters, numbers or hyphens.

Each deployed agent revision owns a reusable PPS pipeline and input repo. The manager handles conditional edges between pipelines. The [native project](http://localhost:4000/project/pam-chat) shows the pipeline and repository topology. **Runs** shows the actual cross-agent graph. Parent commit references and output digests travel in each child's input. The native output commit contains `output.txt`, `agent.json` and `digest.txt`. A running agent is a stable identity with a new disposable VM for each invocation. Idle PPS workers can scale to zero.

## Connect a main model

Prepare the [pilot reviewer context and pachd forward](separate-cluster.md#9-connect-codex-and-have-it-create-an-agent). From the Agent Manager root, run `./pamcodex --manager` with a matching client and Manager build. In Codex, enter `/mcp` and look for `pachyderm_state` and `pachyderm_run`. Before managed calls, the client checks that your active pachctl project is `pam-chat` and the connected cluster matches the Manager deployment. The Manager uses its own project writer for accepted work. You can close the client after submission and look up the run later by conversation and request ID.

The default `./pamcodex` session offers [native pachctl tools](pachctl-mcp.md). Those tools use your local login. For a certificate-only Manager connection, other stdio clients can launch the absolute path to `pam` with `["platform"]`.

To create a named input repository and pipeline or submit work to an exact pipeline revision, follow [Create a Pachyderm repository, pipeline and job from MCP](mcp-native.md). It includes a two-job example and the checks for a matching Manager build.

Try this prompt with the manager tools enabled.

> Use only the `pachyderm_*` Manager tools to run the saved sales-review workflow in conversation my-sales-test with request ID sample-1. Send the JSON array [{"region":"west","amount":10},{"region":"east","amount":30},{"region":"east","amount":20}]. Show me the run link. Stop at the approval gate and tell me what I should inspect. After I approve in Console, retrieve the verified reviewer output and compare the mean with the statistics step.

Use a stable conversation and fresh request ID for each message. An identical redelivery of a run request returns the same run. A conflicting payload is rejected. Use **Activity** to reconcile uncertain operations before retrying. The robot can create and deploy its own revisions, build workflows, operate runs, write conversation memory and perform evaluations. Only the local reviewer can approve, deny, suspend, retire or request commit recovery. Model clients share one project identity. The audit records platform transitions and sanitized tool names and outcomes. A client may report `audit_unconfirmed` if the call completed but audit delivery was lost. Unsent messages, private reasoning and unrelated tools are outside that record.

## Control and recovery

- Pause prevents new scheduling and VM claims. Claimed work may finish. Resume checks the pinned revisions. A submitted native job retains its original deadline while paused, so pause before a long wait or use an approval step.
- Cancellation fences late results and requests a stop for the specific native job. An unknown result requires inspection. A worker renews its leases while connected. A lost lease expires after about 100 seconds. The manager never automatically resubmits an ambiguous input or repeats a sandbox attempt.
- If the manager has every receipt and input commit for an interrupted run, **Recheck commits** repeats read-only verification. The run remains paused for review. If there is no receipt, inspect the job and VM before explicitly retrying. Retry creates a linked run pinned to the original revisions and memory. Retrying a step can reuse verified results outside its branch.
- **Governance** shows delegation, permissions and approval gates. **Memory** stores versioned conversation values, up to 1,000 characters in a snapshot. Language agents receive these values as prompt data. **Metrics** counts tokens reported by local inference and excludes reused work. Zero API charges exclude local hardware and electricity. **Evaluations** checks literal substrings in verified outputs. These checks do not establish correctness independently.

## Operator notes

The prepared pilot uses Docker Desktop, release and namespace `pam-e237-pilot`, project `pam-chat`, the local authenticated publisher, the cached Console and relay images, the private psycopg wheels, and the OpenShell VM gateway and model assets described in [the local setup](chat.md). Keep private material under the ignored `.runtime` directory. Use the standalone checkout for all commands.

```sh
python3 -B -S ops/platform-install.py
```

The installer verifies the local release, builds an arm64 image offline, imports it to desktop-worker and configures Console. It uses a single Recreate deployment with a PostgreSQL sidecar bound to loopback and a separate 2 GiB PVC. It does not use the Pachyderm database. A database advisory lock protects the pilot writer. State is one JSON document. This is a small single-project pilot without high availability, tenant separation or automatic backups. Only redeploy with no in-flight submission. Recheck credentials when the pilot is recreated. The manager's client certificates are valid for 30 days. Run the installer with `--rotate` to replace them and restart clients.

## Start the local services

With Docker Desktop running, use the standalone checkout on the Mac.

```sh
./pam local start
./pam local status
```

The first command starts a detached supervisor for the localhost Console forward on port 4000, the OpenShell VM gateway on 17671 and the worker. It checks the existing Docker Desktop pilot and leaves existing listeners and active workers alone. Repeating the command checks readiness without launching another supervisor. You can close the terminal. After a Mac restart, run the start command again.

If a managed process exits, the supervisor restarts it. Check the private logs in `.runtime/services` if startup fails. Once runs have finished, `./pam local stop` stops only the processes this supervisor launched. It leaves the cluster, saved runs and independently started services in place.

The manager and PostgreSQL run in Kubernetes. Execution needs the separate worker and gateway, currently on this Mac. The worker checks the local OpenShell VM driver and launches only packaged guests. It runs up to two VM tasks and serializes local Llama inference. A disconnected worker leaves new runs queued. The worker and client have different mutually authenticated certificates. By default each opens its own private Kubernetes tunnel. To use an existing secure loopback tunnel to manager port 8082, set `PAM_MANAGER_PORT` to its local port. A separate worker machine needs its own supported VM gateway and assets, only the worker client profile under `native/platform/worker`, and that private tunnel. This pilot was exercised with the worker on the Mac.

Earlier `./pam mcp` and `./pam chat` sessions have independent histories. To reopen the older MCP service in Codex, use `./pamcodex --legacy`.
