# B34 production decision

**Hold production.** Run the offline [tracker check](../harness/pach_harness/release_check.py) from the Agent Manager root.

```sh
cd harness
python3 -B -S -m pach_harness.release_check
```

Exit 2 means the [tracker](../planning/backlog.csv) passed structural checks and release remains on hold. Exit 1 means the tracker is unreadable or differs from the expected schema, 41 ticket IDs, dependencies, status vocabulary or B34 criteria. Review the discrepancy before relying on the report. Neither result authorizes staging, production or a target write.

B34 depends on B30, which requires B29 staging qualification and M06 human review. The full chain covers B01–B30 and M01–M06. The report lists queued or blocked prerequisites for triage. Every ticket still needs independent evidence for its acceptance criteria. A pilot label cannot establish production readiness.

## Independent evidence for the candidate

Record the exact build and target environment alongside each result. The checker does not ingest operational records, sign decisions or contact a cluster.

| Condition | What the release reviewer needs |
| --- | --- |
| Support | Supported component versions, patch owner and escalation route. Compare the [pilot pins](stack.lock.json) with the candidate. |
| Load | Agreed concurrency and latency goals, measured queue delays, failures and recovery under representative load. |
| Data region | Allowed locations for model traffic, artifacts, logs and backups, with observed routing and retention. |
| Key rotation | Named custodian, rotation and revocation test, old-key rejection and independent verification of retained evidence. |
| On-call | Responsible team, alert thresholds and an acknowledged paging exercise. |
| Rollback and failure | Timed rollback and restore, matched commits and chunks, fenced old writers, no duplicate effects and reconciliation of unknown outcomes. The [offline rehearsal](restore-check.md) covers only synthetic fixtures. |

An authorized reviewer must make a separate decision for the exact candidate and environment. Keep the hold when evidence is missing, stale or contradictory. Recheck affected evidence after any change.
