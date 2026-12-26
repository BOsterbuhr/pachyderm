---
name: pachyderm-architecture
description: Trace Pachyderm requests, file storage, pipeline execution and Kubernetes deployment in this checkout. Use for architecture questions, debugging and change-impact reviews involving pachd, PFS, PPS, workers, clients or Helm.
---

# Pachyderm architecture

Start with one observed event or proposed change. Identify the project, repository
and branch or commit, pipeline and version, and job or datum when applicable.
Keep only the identifiers needed for the trace. Run commands from the Git root.

## Pick a starting point

| Question | Reference | Where to go next |
| --- | --- | --- |
| How do the components work together? | [Walk through an image pipeline](references/walkthrough.md) | Match a commit set to jobs and datums. |
| Which process, API or store owns this? | [Runtime, clients and transactions](references/runtime.md) | Trace startup, authorization, state and transactional boundaries. |
| Where did my file or commit go? | [PFS and storage](references/pfs.md) | Check branch resolution, fileset attachment, finalization and retention. |
| Why did a job start, stall, skip or fail? | [PPS and workers](references/pps.md) | Follow the pinned version, inputs, worker leader, datum hashes and output. |
| Why is a service or worker missing? | [Deployment and routing](references/deployment.md) | Check actual overrides, routes and runtime controllers. |

## Use the evidence

- Follow the linked caller, state change and reader in the current code. Distinguish
  the production entry point from test wiring and generated stubs. If an anchor
  moved, search by symbol with `git grep -n`. Source and effective configuration
  take precedence over these notes.
- For a failure, find the last confirmed state and the next component that must
  act. For a change, follow that boundary in both directions, including client
  compatibility and stored data. Cite files and symbols, a relevant test, what
  was actually checked and any remaining uncertainty.
- Use the [repository guide](../../../AGENTS.md) for ownership and validation.
  Reading a cluster test provides evidence about expected behavior. Running one
  can change or delete data.

## Check for changes

Each reference records the revision it describes. Run the read-only
[source checker](scripts/check_sources.py) from the Git root when revisiting a
topic after an update or editing these notes.

```sh
python3 .agents/skills/pachyderm-architecture/scripts/check_sources.py
```

The checker compares linked files with each reference's revision, including
local edits. It cannot detect changes to unlinked callers or prove semantics.
Review changed files and relevant new callers. If the revision is unavailable,
inspect the current source directly. When updating these notes, keep stable
symbol names, fix moved links, and advance a reference's revision only after
rechecking that topic against a committed snapshot. Flag uncommitted differences
separately. Keep session history, secrets and machine-specific paths out of the guide.
