# Agent Manager database rehearsal

B06 supplies a PostgreSQL database and a transactional outbox for the manager.
The current dispatch service still uses SQLite. No pilot data has moved. Do
not install these migrations on the Pachyderm PostgreSQL server.

## Verify in isolation

Use an unprivileged account, a private temporary filesystem and a matching
PostgreSQL 13+ toolchain (`initdb`, `pg_ctl`, `psql`) on the executable path.
From the manager repository root, run

```sh
bash core/tests/manager-db.sh
```

The script takes no target arguments. It starts a new local server in a private
directory under `/tmp`, with TCP disabled, an empty client environment and
socket trust confined to that directory. The bootstrap and tenant logins are
test fixtures. The exit trap stops this instance and removes its directory.
The same test is opt-in through the harness with `PAM_TEST_POSTGRES=1`.
Use a disposable environment that can allocate PostgreSQL shared memory.

The rehearsal passed on PostgreSQL 13.6 in a disposable container with no
network or host mounts. It verified migration order, rejection of old and
future versions, tenant isolation, immutable events, rollback, competing
submissions and lease claims, stale fences and lost responses. The final
success line is `manager database verified`. This covers one database server
and synthetic clients. It establishes no production rollout or failover result.

## Provisioning contract

1. On a fresh, dedicated server connect to `postgres` as the bootstrap
   administrator. Apply [000_database.sql](../core/migrations/000_database.sql)
   once using `psql -X -v ON_ERROR_STOP=1`. The script creates two non-login
   roles and a database named `pam_manager`. Database creation cannot share
   a transaction with role creation. Inspect any partial failure before retry.
2. In `pam_manager`, apply [001_manager.sql](../core/migrations/001_manager.sql)
   and [002_delivery.sql](../core/migrations/002_delivery.sql) in order. Each
   migration sets the owner role, takes a transaction advisory lock and records
   its version in the same transaction. Quiesce clients before any upgrade.
3. Provision a dedicated non-admin login for each tenant. Grant only
   `pam_runtime`. As the migration owner, bind the login's role OID to a
   tenant in `pam.tenants`. Keep the owner, operator and runtime identities
   separate. Never pass database credentials into a model or worker.
4. As that login, run [startup.sql](../core/migrations/startup.sql) on every
   new connection. Require exactly the configured tenant on success. Discard
   the connection on error or mismatch. Partition pools by login. The database
   matches the exact authenticated login against pg_roles. Mixed-case
   names remain distinct. Changing a session setting or
   switching roles cannot select another tenant. Remove the mapping before
   dropping a login. Recheck all OIDs after a logical restore.

## Dispatch contract

Use short transactions at READ COMMITTED. Open a run with `pam.open_run`
and submit its logical call with `pam.enqueue` in one transaction. Persist
stable request and call UUIDs upstream. Hash the canonical request including
the project, revision, policy and input pins. Reusing a key with different
arguments fails. Retrying the same arguments returns the existing ID.

Claim the delivery with `pam.lease` using a worker UUID and 1–300 seconds.
Keep the returned fence. Commit `pam.begin_attempt` with the exact worker
and fence **before** one remote call. If the commit is uncertain, withhold
dispatch. Record the verified receipt digest with `pam.finish_attempt`, or
pass SQL NULL for an uncertain result. The delivery trigger appends the
transition event inside each transaction. Sequence numbers may have gaps.

Only a lease that expired before dispatch can be reclaimed. Treat an expired
in-flight row or unknown outcome as a reconciliation hold. Never automatically
retry a remote effect. Preserve independent receipts and compare the ledger
against a trusted external watermark before resuming after recovery. Runtime
privileges and event triggers cannot protect against a database administrator
or a rollback of the entire database.

The manager still needs a PostgreSQL runtime adapter, a reviewed data migration
and a recovery exercise that tests independent watermarks and lost volumes.
Keep existing dispatch ownership unchanged until those gates pass.
