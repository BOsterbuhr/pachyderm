# Find cases affected by a withdrawn revision

B32 is an offline review exercise. A manager can mark one revision withdrawn in memory or retain the decision in a private local ledger. The result groups affected runs, agents, files and jobs by the responsible team's local queue. Nobody receives a message. No policy, pipeline, grant, signed record or target changes.

From `harness`, use Python 3.11+ and a local OpenSSL installation.

```sh
python3 -B -S -W error -m unittest discover -s tests -p 'test_impact*.py' -v
```

The checked-in [signed pilot](../evidence/signed) has three jobs for spec commit `ebf1ee1ff62f416094893178ddf56ff6`. Only one references the report at `evidence-a4.user@e68df05d54c34c7ebca2af3b2fd3d763/report.md`. The tests also sign disposable cases, replay a withdrawal in reverse inventory order and check that colliding run, project and commit IDs cannot expose another tenant's results.

## Host contract

1. An operator supplies an inventory of `pach_harness.impact.Admission` records. Each binds a tenant, project and owner queue to the expected SHA-256 of the canonical signed snapshot, the archive directory and the independently trusted public key. Obtain the digest and binding from the custodian. The v1 archive omits tenant and owner. Never derive these fields from an uploaded manifest, native labels, task text or request parameters. The included key and digest serve only the synthetic exercise.
2. Build `ImpactIndex(inventory, authenticate=verify_session, policy_path=policy)` inside `contextlib.closing`. Keep the inventory, paths and authentication function under host control. The adapter must verify the credential and return a fresh `native_identity.Principal`. The index checks that identity against the current operator mapping on **every** call. Expose only the lookup operation to observers and the withdrawal operation to managers. The request supplies no tenant or project.
3. Query an exact `Revision`. Use the PPS spec commit, or a user repo, immutable commit and full path for a PFS report or output. A file match includes the directly linked job and its paired file when present. The agent and parent describe delegation. An ancestor's task alone establishes no file dependency.

```python
from pach_harness.impact import Revision

spec = Revision("spec", "review-notes", "ebf1ee1ff62f416094893178ddf56ff6")
report = Revision("user", "evidence-a4", "e68df05d54c34c7ebca2af3b2fd3d763", "/report.md")
before = index.lookup(observer_session, report)
queues = index.withdraw(manager_session, spec)
after = index.lookup(observer_session, spec)
```

A match returns `routes` keyed by owner, with each entry bound to its run ID and snapshot digest. File bodies are omitted. An unknown or foreign revision returns empty routes and cannot create a withdrawal. A denied session raises `PermissionError`. Discard any displayed copy on denial. A previous local export cannot be recalled.

## Rebuild and limits

`index.rebuild()` reopens the fixed inventory through [archive verification](archive.md), checks completeness, project and pinned bytes, then rebuilds a read-only, in-memory SQLite projection. The build rejects duplicate run IDs within a scope, reuse of one signed snapshot across admissions, and conflicting file digests or pipeline images at the same scoped revision. A failed rebuild disables queries until the inventory verifies again. Restore the approved copy and rebuild. Never substitute a new digest to clear an error.

By default, withdrawal markers survive a rebuild on the same instance. A new disposable instance starts unmarked. An authorized manager can replay the same withdrawal against the same inventory to regenerate identical queues. Treat the output as a review aid with no durable revocation, external delivery or independent custody. Empty results cover only the admitted cases. This exercise cannot establish inventory completeness, native authorization, source approval, downstream use outside recorded jobs or an external effect. B30 and release qualification remain open.


## Recover local withdrawals

Use `PersistentImpactIndex` for a fixed, operator-admitted inventory on a local filesystem with directory locks, atomic replacement and fsync. Supply a dedicated private directory with mode 0700. Use one host thread per instance. Retain its checkpoint in an independent trusted register. Keep this register and the ledger path private and separate from the signed archive. Never accept either value from the caller.

```python
from contextlib import closing
from pach_harness.impact_recovery import PersistentImpactIndex

settings = dict(authenticate=verify_session, policy_path=policy,
                ledger_path=private_dir / "withdrawals.json")
with closing(PersistentImpactIndex(inventory, checkpoint=None, **settings)) as index:
    register.save(index.checkpoint)
    queues = index.withdraw(manager_session, spec)
    register.save(index.checkpoint)

with closing(PersistentImpactIndex(inventory, checkpoint=register.load(), **settings)) as index:
    current = index.lookup(observer_session, spec)
```

The host supplies `register`. Its load must fail if no current trusted digest exists. Only use `checkpoint=None` for intentional first-time setup. It refuses to overwrite an existing ledger. The 0600 file holds scoped revision keys and an inventory digest. It contains neither credentials nor report bodies. Reopening verifies the signed cases, public key bytes, tenant, project, owner queues and snapshot digests. Inventory order may change. Current session and policy checks still apply to each request, including repeats by the original manager. A revoked manager's previous withdrawals remain effective.

Serialize changes with the trusted register. Record the new checkpoint before distributing results. If writing either copy fails or their digests differ, stop routing and reconcile with the independently retained history. Never clear the ledger or bless the file's current hash to recover. Concurrent writers with stale pins must reopen after reconciliation. The 1 MiB ledger has no automatic pruning. Rolling back both local state and the independent register together defeats this check. Live routing, independent inventory custody and notification delivery still need qualification.
