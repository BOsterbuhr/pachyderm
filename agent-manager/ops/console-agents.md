# Create and watch an agent in Console

Use the prepared Docker Desktop pilot with the [local Console build](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot) and its port forward running. Open [Agents](http://localhost:4000/project/pam-agents/agents) or choose **pam-agents → Agents**. Keep `localhost` in the URL. Sign in through Dex as `reviewer@pam.local` using the password in the operator's private `.runtime/native/oidc/reviewer.json`. The [six-agent review](embedded-review.md) remains a separate, read-only page.

## Try the sample brief

If you see **Capacity reviewer** in **Saved agents**, select it and choose **Run** to try the installed example. Review its permissions before approving publication. To build your own version, follow these steps.

1. Choose **Create agent**. Name it **Brief reader**, select **Qwen 2.5 · 0.5B** and enter “Extract facts from the source text only. Keep the response short and accurate. Do not do any calculations or recommend deployment.” under **System instructions**.
2. Enter this **Objective**.

   > Summarize the cart capacity brief. List the current replica count, planned replica count, CPU per replica and free CPU as four separate labeled facts. Include the units and stop there.

3. Keep **Isolated** under **Sandbox**. Check **Read a PFS file** and leave **Repository** at `agent-inputs` and **File path** at `/brief.txt`. Check **Delegate to a specialist** to see a second pass using the same model and shared output budget.
4. Check **Require approval**. Leave **Publish to PFS and run PPS** off for a draft only. To create a real versioned report and run a local pipeline after approval, turn it on now.
5. Choose **Save & run**. Keep the tab visible. Console polls the active run about once a second. Select **Specialist** or the main agent under **Agent hierarchy** to follow each response. **Activity** shows tool calls and links to the exact file versions and job when available.
6. At **Needs approval**, check the facts against the original brief. It lists three current replicas, five planned replicas, 250 millicores per replica and 400 millicores free. The small model sometimes confuses per-replica and total CPU. Choose **Reject** to stop or **Approve** to finish the draft or publish it as configured. This is a check by the signed-in user. No application is deployed.

## Check a published report

With publication enabled, the project's publisher writes a new commit at `agent-reports@master:/report.md`. The `agent-review` pipeline produces a SHA-256 digest and line, word and byte counts. Look for **Verified the report job and file digest** in **Activity**. This verifies the report bytes and job lineage. Check the model's conclusions yourself.

Approval is optional. Leaving it off allows automatic publication, even for a scripted demo or scheduled run. Once **Publishing** begins, cancellation is unavailable. If publication is uncertain, check the report commit and job using the run ID under **Run configuration** before starting another run. A failed run may already have written a report.

## Manage runs

- **Pause** and **Resume** apply to queued or running work. A paused generation holds the single worker. **Cancel run** stops the run before publication. An in-flight model request can still consume tokens.
- In **Saved agents**, change **Objective** and choose **Run** for a one-time task. **Edit → Save changes** creates a new revision. **Run history → Run again** uses that run's original settings and objective. Each run reads the current finished `master` head, so the file may have changed. Use **Compare with** to see two outputs and their metrics side by side.
- Enable **Run on a schedule** to repeat the saved objective, starting one interval after saving. The schedule continues with the browser closed. It skips a due run if the same agent has unfinished work, including a draft awaiting approval. Uncheck the option and save to stop future runs. **Delete** also stops future runs and preserves history. Cancel outstanding work separately. If publication fails and the schedule is suspended, check the previous job before saving the schedule again.

## Local limits

Use synthetic text. The pilot stores instructions, objectives, activity and output on the cluster. Keep credentials and sensitive data out of prompts and files.

- **Restricted** disables repository access. **Isolated** allows only the selected tools. Neither mode executes arbitrary code or creates a per-run VM. Select one nonempty UTF-8 file up to 32 KiB from `agent-inputs` or `agent-reports`. Qwen uses the first 2,800 characters.
- Qwen runs locally on the CPU. **Scripted demo** counts words and lines and estimates usage without calling a model. Both have zero API fees. **GPT-6.3 Astra** requires a configured, funded API key. It sends instructions, task and selected context to the remote service. Its API cost is unavailable in Console.
- The defaults are 512 output tokens and a 300-second timeout. Token totals update when each model call reports usage. The timeout excludes pauses and approval waits. Publication can continue beyond that timeout.
