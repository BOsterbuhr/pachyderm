# Agent Manager project

Read README.md and planning/backlog.csv before editing. Check the current branch,
HEAD, staged diff, unstaged diff and untracked paths. Preserve unrelated work.
The lead coordinates work across the manager and the Pachyderm fork.

## Commits by owner and ticket

- The agent making a change commits it personally. Give each ticket its own
  commit, including relevant tests and documentation. If several agents share
  a ticket, each commits their own part. Commit any later fixes separately.
- Use an isolated Git worktree or a non-overlapping assignment. Stage exact
  paths, inspect the staged diff, run relevant tests and check whitespace.
  Never include another owner's changes. Keep configured Git identity intact.
- Begin the subject with the ticket in brackets, for example
  `[B18] Validate the worker receipt`. Include an `Agent: worker_engineer`
  trailer identifying the actual role. For coordination changes use
  `[workflow]` or `[handoff]`. Return commit IDs, checks and remaining gaps.
  Read-only review produces findings without an empty commit.
- The lead integrates commits individually, preserving attribution and ticket
  boundaries. Check the standalone tree against the agent-manager subtree
  on the fork. Only the lead publishes to authorized remotes and branches.
  Never push to upstream, rewrite published history or commit private data.

## Verification

Run the offline suite from harness with
`python3 -B -S -W error -m unittest discover -s tests`. Before live work,
verify the dedicated Docker Desktop context, namespace and release.
Keep private runtime files, credentials, local logs and databases out of Git.
Publish only synthetic, reviewed evidence. Never pass deployment credentials
to a model or run user tasks inside a credentialed worker.
