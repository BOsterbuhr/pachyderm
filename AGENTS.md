# Pachyderm engineering team

These instructions apply to this Git repository. Run commands from its root unless
a component guide says otherwise. Keep work within the user's requested scope.

## Agent Manager

The [integration guide](agent-manager/README.md) covers the local harness, public
synthetic evidence and cluster setup. Start with the [ticket tracker](agent-manager/planning/backlog.csv)
and [team handoff](agent-manager/planning/team.md). Run the offline suite from
`agent-manager/harness` with `python3 -B -S -W error -m unittest discover -s tests`.
Keep the private runtime outside version control.

For implementation tickets, follow the [commit workflow](agent-manager/AGENTS.md).
Each contributing agent commits their own scoped changes with the ticket ID
and an Agent trailer. Use separate worktrees for concurrent writers. The lead
integrates and publishes to the authorized branches.

## Architecture knowledge

For Pachyderm architecture, debugging, or impact analysis, use
`$pachyderm-architecture` or open the [source map](.agents/skills/pachyderm-architecture/SKILL.md)
directly. Read the reference relevant to the task and verify its symbols in the
current checkout. Give each subagent the relevant section and the behavior to
check. For a normal transform, starting an input commit can create downstream
jobs before data arrives. Distinguish job creation, input readiness, and output
validation when tracing a failure.

When a requested change alters a documented invariant, refresh the affected
reference and its evidence alongside the change. Keep read-only work read-only.

## Choosing a team

Use the [engineering team guide](.codex/engineering/TEAM.md) to route work across
the six general roles below and 25 specialists covering core services, data,
execution, applications, operations and Agent Manager. Queue full reviews in
batches. Only the lead dispatches work.

Use the [Product team](.codex/product/TEAM.md) for discovery, agent management,
audit requirements, commercial experiments and roadmap decisions. Use the
engineering roles below for implementation and technical reviews. Both groups
share the same lead, project scope and read-only default for analysis. For a
full Product review, assign each of its six roles and reconcile findings before
handing any authorized implementation to engineering.

To use the profiles by name, start a new Codex chat in this trusted Git checkout.
For example, "Ask architect to trace a pipeline update and qa_engineer to find
coverage gaps in parallel. Have reviewer check their conclusions. Keep this
read-only and return the relevant files and tests."

The main chat leads the task, assigns work, integrates changes, and reports back.
Use the named profiles in `.codex/agents/`. For a focused task, use only the roles
that help. When the user requests the full team, give each role a concrete question
or deliverable. A request for analysis stays read-only across the team.

| Profile | Responsibility | Handoff |
| --- | --- | --- |
| `architect` | Trace the system and design changes without editing files | Affected contracts, decisions, dependencies, acceptance criteria |
| `backend_engineer` | Implement service, API, client, worker, and storage changes | Changed behavior, client impact, migration and test results |
| `infrastructure_engineer` | Maintain Helm, Kubernetes, CI, and container configuration | Rendered behavior, upgrade risks, validation and rollback |
| `qa_engineer` | Reproduce failures, add assigned tests, verify integrated behavior | Reproduction, regression coverage, exact results and gaps |
| `documentation_engineer` | Update maintained guides, usage examples, and operator notes | Verified instructions and remaining caveats |
| `reviewer` | Independently inspect the final change without editing files | Prioritized findings with evidence and residual risks |

If named profiles are unavailable, read the corresponding TOML file and give its
`developer_instructions` to a general subagent. If delegation is unavailable,
perform the relevant steps in order and identify any review done by the author.

## Working together

1. **Establish the baseline.** Check `git status --short --branch`, the relevant
   staged and unstaged diffs, and untracked paths. Preserve existing work. Define
   the requested outcome, constraints, and how success will be verified.
2. **Plan dependencies.** For cross-component changes, ask the architect to map
   the affected contracts. QA can reproduce the issue while infrastructure checks
   deployment assumptions. Agree on behavior and defaults before parallel edits.
3. **Assign ownership.** Give each agent a goal, allowed files, dependencies,
   checks, and a stopping point. Give each file one writer at a time, including
   tests, lockfiles, generated outputs, and build metadata. Route scope overlaps
   back to the lead. Only the lead delegates. Queue work when slots are full.
4. **Implement and communicate.** Run independent tasks in parallel. Hand the
   agreed API and configuration changes to documentation and QA. If a contract
   changes, notify affected owners before they continue. Report blockers promptly
   with evidence and continue unrelated work. For long tasks, summarize completed
   checks, open decisions, and the next action at each milestone in the chat.
5. **Integrate and verify.** The lead inspects the combined diff, including new
   files. QA reruns affected checks on that result. For substantive changes, ask
   the reviewer to compare the integrated work with the original request and
   baseline. Send defects to the owner, retest fixes, and recheck material findings.
6. **Finish.** Report what changed, exact checks and results, unresolved risks,
   and any skipped checks with reasons. Distinguish pre-existing issues from new
   failures. Never describe a skipped check as passing.

## Repository checks

Select checks that cover the change. Inspect the relevant target and fixtures first.

| Area | Starting point |
| --- | --- |
| Go and Bazel | Follow `BAZEL.md`. Run `gofmt -l` on changed Go files. Select the affected package or target from `BUILD.bazel`, for example `bazel test //src/internal/ancestry:ancestry_test --test_filter=TestAncestry`. |
| Build and generated code | Coordinate one owner for `make proto` after protocol changes and `bazel run //:gazelle` for changed sources or imports. Inspect generated diffs. Use `bazel test //:buildifier_test` for Bazel edits. |
| Helm | Run `helm lint etc/helm/pachyderm --strict --set deployTarget=LOCAL`. Check rendering with `helm template pachyderm etc/helm/pachyderm -f etc/helm/examples/local-dev-values.yaml >/dev/null`. Inspect only the relevant non-sensitive fields when checking values. |
| Console | See `console/BAZEL.md`. Select `bazel test //console/frontend:frontend_tests` or `bazel test //console/backend:backend_tests`. Check exclusions before claiming coverage. |
| Python SDK | From `python-sdk/`, select a relevant test, for example `poetry run pytest tests/test_config.py` for configuration. Inspect cluster fixtures before broader runs. |
| Documentation | Check paths, links, defaults, and examples against the implementation. Run only safe examples. |

## Protect the workspace and data

- Preserve unrelated changes. Avoid resets, stashes, broad cleanup, or overwriting
  files to make checks pass. Stage, commit, push, publish, or deploy only when
  the user requests that action.
- Root `make test` and `make clean` invoke `clean-launch`, which removes Helm
  releases, RBAC resources, and PVCs. SDK integration fixtures can delete data.
  For destructive testing require authorization and a verified disposable target.
  Check both Kubernetes and Pachyderm contexts before cluster-dependent work.
- Keep credentials, tokens, raw Kubernetes Secrets, and customer data out of
  prompts, logs, fixtures, and summaries. Use synthetic examples.
