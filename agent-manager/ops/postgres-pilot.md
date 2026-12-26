# Native registration through PostgreSQL

A fresh, disposable project now connects the companion client, one native PPS worker, the manager outbox and the OpenShell broker. A synthetic capacity review costs one unit. The companion uses the same run ID as the dispatch. The controller pins the revision to the task, validator source, image and isolation policy. The worker receives a separate registration certificate and no database login. Only the manager can claim a verified delivery.

## Check storage first

On the prepared Apple silicon host, use the Docker Desktop context and the matching local images pinned in [the container runner](../core/tests/postgres-containers.py). The operator's private runtime must contain the three pinned, predownloaded Linux ARM64 CPython 3.12 wheels in `pydb`. [The driver installer](../harness/pach_harness/postgres_config.py) checks their hashes on both sides. Run from the manager repository root.

```sh
umask 077
export RUNTIME="$PWD/.runtime"
python3 -B -S core/tests/postgres-containers.py "$RUNTIME"
```

This checks the committed revision. Two unprivileged containers with networking disabled share a temporary socket volume. The test creates its own database. It exercises policy denials, wrong pins, the worker protocol, takeover by another writer, a missing claim reply, lease races and suspension before and after consumption. The test uses separate database logins on one host. It also checks migration of five existing SQLite states, including one uncertain claim and one completed result.

## Exercise the native worker

Use only the [dedicated authenticated installation](native-auth.md) with the registered local VM gateway running and the trusted pachd forward on port 30650. Keep loopback port 18443 free. Run from the same shell.

```sh
(cd harness && python3 -B -S -m pach_harness.postgres_pilot --runtime "$RUNTIME" --synthetic-only)
```

Each invocation creates a new project. A temporary PostgreSQL 13.6 instance in a separate container accepts only local Unix socket connections with peer authentication. The service initializes a new ledger. The client submits twice with the same key, checks a pending export and suspends a separate submission. The worker registers the prebound input. A fresh client reads the pinned job after a deliberately discarded release reply. One broker claim starts one VM. An observer sees an unknown outcome until the completion journal reconciles the discarded completion reply. The final unsigned export reports a completed review and an unknown target effect. No external change is authorized.

The [recorded checks](../evidence/postgres-pilot.json) cover two native dispatches, one with companion admission. The capacity decision was HOLD in each case. Each VM was deleted. The temporary pods and listeners were removed and the pipelines stopped. A preliminary startup stopped before provisioning because the database bootstrap required a writable temporary directory. The pod now provides a dedicated memory volume.

The database uses an empty directory volume. **Pod removal discards its state.** The private host retains case records. Keep an interrupted dispatch on hold under its original IDs. Never resubmit it against a fresh ledger. The default retained SQLite pilot is unchanged. This path covers one authorized native task per run. Distributed execution of the entire agent tree, a retained PostgreSQL deployment, independently verified restore and failover remain open.

## Import a cold dispatch snapshot

Use a dedicated manager database. After the [version 2 migrations](manager-db.md), install `core/migrations/dispatch.sql`. Add `dispatch_import.sql` for the offline importer. Add `control.sql` for new companion scopes. Apply each file once using the database bootstrap identity. Keep the runtime login separate. A new companion scope must be empty. Imported dispatches preserve their original protocol.

1. Quiesce every source writer. Verify independently which ledger, generation and checkpoint should be current. Preserve a backup. A self-computed checksum cannot establish freshness.
2. Use a private, owned 0700 directory containing a regular, single-link 0400 SQLite v4 copy no larger than 64 MiB. The importer requires one tenant and project, no journal or WAL files and the externally trusted file digest and ledger ID.
3. Use [migrate_dispatch](../harness/pach_harness/dispatch_import.py) with a dedicated non-superuser migration login, `NOINHERIT`, membership in `pam_migrator` and database CONNECT. The [integration test](../core/tests/import_dispatch.py) shows the parameters and readback. Existing target data or a mismatched source aborts the import.
4. Reopen with the same ledger ID and initialization disabled. Compare all original bindings, receipts, pending deliveries and uncertain claims independently. Never replay a spent claim. Keep the old writer stopped. If validation fails before new traffic, isolate the destination and reconcile before returning to the preserved source. After new traffic, a direct return to an older snapshot can repeat work.

No existing pilot volume was migrated. The importer covers the dispatch ledger only. It does not migrate agent trees, model identities, PPS schedules or the complete Pachyderm installation.
