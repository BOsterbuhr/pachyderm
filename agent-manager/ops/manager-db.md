# Agent Manager database rehearsal

B06 supplies a PostgreSQL database and a transactional outbox for the manager.
The retained dispatch service uses SQLite. [Native PostgreSQL dispatch](postgres-pilot.md) runs separately with a fresh ledger. No existing pilot data has moved. Do
not install these migrations on the Pachyderm PostgreSQL server.

The [B24 suspension rehearsal](suspension.md) adds an optional extension for newly
enrolled runs. Its worker exit and stale transaction checks use the Docker sidecar.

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

Keep transactions short. Open a run with `pam.open_run`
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

## Python adapter

[PostgresStore](../harness/pach_harness/postgres_store.py) binds one tenant
and project to a trusted zero-argument psycopg 3 connection factory. Supply
a fresh, idle connection with autocommit off, ordinary tuple rows, and a
dedicated login. Configure timeouts at the trusted factory. Each transaction
checks the schema and exact tenant, rejects privileged sessions, and closes
its connection. It forces synchronous local commit acknowledgment and
rejects an instance with fsync disabled before admitting any work. The
sidecar deliberately supplies asynchronous connections and verifies this
override. Local WAL durability cannot prevent lost writes after a stale
replica promotion or a volume rollback.

REPEATABLE READ keeps login mappings stable during each
transaction. Concurrent writes can produce a serialization conflict. Stop
work during a migration or a change in tenant ownership.

```python
from pach_harness.postgres_store import PostgresStore

store = PostgresStore("alpha", "pam-review", connect_alpha)
item = store.enqueue(request_id, request_digest, call_id, payload_digest)
# After validating the intended payload against its pin, attempt once.
result = store.dispatch(item.delivery_id, worker_id, verified_attempt, seconds=60)
```

Use Python UUID objects for IDs and lowercase SHA-256 hex strings for pins.
The manager supplies `connect_alpha` and `verified_attempt`. The latter
receives the committed in-flight delivery, verifies the stored pins against
the intended operation, and returns a verified receipt digest or None. Its
exceptions and malformed results become unknown outcomes. There is no
transaction open during the callback. No automatic retry occurs.

Use `inspect(delivery_id)` after a lost acknowledgment. If the initial
enqueue reply was lost, repeat only the same four enqueue arguments to
recover the IDs. A failed commit can still be durable. A failed begin
acknowledgment suppresses the callback. An interrupted or expired attempt
can remain in flight. Search with `search("pending")` for queued or
expired unstarted leases and `search("held")` for all in-flight and unknown
outcomes. Neither search claims a delivery. Use the last delivery UUID as
`after` to page by ID, at most 100 records at once. Restart scans to catch
newly eligible rows. Never retry an effect based on a failed client call.

## Rehearse with two authenticated logins

The adapter check passed on PostgreSQL 13.6 and Python 3.12 with
`psycopg[binary]==3.3.11`. Two disposable Linux containers, each running
as UID 1000 with networking off, shared only a fresh private tmpfs at
`/tmp/pam-b06-share` owned by 1000 with mode 0700. Give each container
private writable temporary storage. The database image must map its UID
to a local username for Unix peer authentication. This fixture maps the
same operating-system user to two PostgreSQL logins. It tests independent
database sessions and tenant grants under one trusted operator.

Start both commands from the repository root within 90 seconds of each
other. Provide the database container with `core/migrations` and the shell
runner. Put the matching PostgreSQL binaries first on its PATH.

```sh
PAM_TEST_SIDECAR=1 bash core/tests/manager-db.sh
```

Give the Python container the [exercise](../core/tests/postgres_store.py),
the harness package and its preinstalled driver. It accepts no DSN or
target arguments.

```sh
python3 -B core/tests/postgres_store.py
```

Require both processes to exit successfully with `manager database verified`
and `manager PostgreSQL adapter verified`. The clients check duplicate and
conflicting calls, tenant and project isolation, competing claims, one
observed callback, lost responses, a simulated crash, and wrong tenant
or incompatible schema on reconnect. Destroy both disposable containers
and their temporary volume together. The original shell-only exercise
still runs without Python.

The deployed dispatch service still requires an explicit cutover, a reviewed
data migration and a recovery exercise with independent watermarks and lost
volumes. Preserve the existing SQLite owner until those gates pass.
