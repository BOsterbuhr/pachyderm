#!/usr/bin/env bash
# Run only with disposable local PostgreSQL binaries. No DSN or host is accepted.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
[[ $# == 0 && $EUID != 0 ]] || { echo "run as non-root, without arguments" >&2; exit 2; }
scratch=$(mktemp -d /tmp/pam-b06-XXXXXXXX)
pgtool() { env -i PATH="$PATH" LC_ALL=C HOME="$scratch" "$@"; }
cleanup() {
    if [[ -f "$scratch/db/postmaster.pid" ]]; then
        pgtool pg_ctl -D "$scratch/db" -m fast -w stop >/dev/null || exit 1
    fi
    rm -rf "$scratch"
}
trap cleanup EXIT
pgtool initdb --no-sync -U bootstrap --auth-local=trust --auth-host=reject \
    --locale=C -E UTF8 -D "$scratch/db" >/dev/null
socket=$scratch
sidecar=${PAM_TEST_SIDECAR:-0}
if [[ $sidecar == 1 ]]; then
    # The operator mounts an empty private Linux tmpfs in both isolated
    # containers. Postgres resolves the common uid for peer authentication.
    socket=/tmp/pam-b06-share
    [[ -d $socket && ! -L $socket && $(stat -c %u:%a "$socket") == "$EUID:700" ]]
    [[ -z $(ls -A "$socket") ]]
    login=$(pgtool id -un)
    [[ $login =~ ^[A-Za-z0-9_-]+$ ]]
    for role in tenant_a tenant_b tenant_synthetic tenant_shop shop_auditor import_owner; do
        echo "pam_probe $login $role" >>"$scratch/db/pg_ident.conf"
    done
    {
        echo 'local pam_manager tenant_a,tenant_b,tenant_synthetic,tenant_shop,shop_auditor,import_owner peer map=pam_probe'
        cat "$scratch/db/pg_hba.conf"
    } >"$scratch/db/peer.conf"
    mv "$scratch/db/peer.conf" "$scratch/db/pg_hba.conf"
elif [[ $sidecar != 0 ]]; then
    exit 2
fi
pgtool pg_ctl -D "$scratch/db" -o "-k $socket -c listen_addresses= -c shared_buffers=16MB" \
    -l "$scratch/server.log" -w start >/dev/null
db() {
    pgtool psql -X -qAt -v ON_ERROR_STOP=1 -v VERBOSITY=verbose \
        -h "$socket" -U "$1" -d "$2" "${@:3}"
}
admin() { db bootstrap pam_manager "$@"; }
alpha() { db tenant_a pam_manager -c "$1"; }
beta() { db tenant_b pam_manager -c "$1"; }
expect() {
    if [[ "$1" != "$2" ]]; then
        echo "expected [$1], got [$2]" >&2
        exit 1
    fi
}
refuse() {
    local code=$1 output
    shift
    if output=$("$@" 2>&1) || [[ "$output" != *" $code: "* ]]; then
        echo "expected SQLSTATE $code from $*, got [$output]" >&2
        exit 1
    fi
}

db bootstrap postgres -f core/migrations/000_database.sql
refuse P0001 db bootstrap postgres -f core/migrations/000_database.sql
admin -f core/migrations/001_manager.sql
refuse 42883 admin -f core/migrations/startup.sql
admin -f core/migrations/002_delivery.sql
refuse P0001 admin -f core/migrations/002_delivery.sql
admin -f core/migrations/dispatch.sql
refuse 42P07 admin -f core/migrations/dispatch.sql
admin -f core/migrations/dispatch_import.sql
admin -f core/migrations/control.sql
admin -f core/migrations/suspension.sql
admin -f core/migrations/scale.sql
admin <<'SQL'
CREATE ROLE import_owner LOGIN NOINHERIT IN ROLE pam_migrator;
GRANT CONNECT ON DATABASE pam_manager TO import_owner;
CREATE ROLE tenant_a LOGIN IN ROLE pam_runtime;
CREATE ROLE tenant_b LOGIN IN ROLE pam_runtime;
CREATE ROLE tenant_synthetic LOGIN IN ROLE pam_runtime;
CREATE ROLE tenant_shop LOGIN IN ROLE pam_runtime;
CREATE ROLE shop_auditor LOGIN NOINHERIT;
GRANT CONNECT ON DATABASE pam_manager TO shop_auditor;
INSERT INTO pam.tenants VALUES ('shop','tenant_shop'::regrole);
INSERT INTO pam.tenants VALUES ('synthetic','tenant_synthetic'::regrole);
CREATE ROLE unmapped LOGIN IN ROLE pam_runtime;
CREATE ROLE "Tenant_A" LOGIN IN ROLE pam_runtime;
CREATE ROLE "Reviewer.Local" LOGIN IN ROLE pam_runtime;
INSERT INTO pam.tenants VALUES ('review','"Reviewer.Local"'::regrole);
INSERT INTO pam.tenants VALUES ('alpha','tenant_a'::regrole), ('beta','tenant_b'::regrole);
SQL
admin -f core/migrations/settlement.sql
expect alpha "$(db tenant_a pam_manager -f core/migrations/startup.sql)"
db tenant_a pam_manager -f core/tests/suspension.sql
db tenant_shop pam_manager -f core/tests/scale.sql
db tenant_shop pam_manager -f core/tests/settlement.sql
expect beta "$(beta 'SELECT pam.startup(2)')"
refuse 42501 db unmapped pam_manager -f core/migrations/startup.sql
refuse 42501 db Tenant_A pam_manager -f core/migrations/startup.sql
expect review "$(db Reviewer.Local pam_manager -f core/migrations/startup.sql)"
expect alpha "$(alpha 'SET ROLE pam_runtime; SELECT pam.startup(2)')"
refuse 55000 alpha 'SELECT pam.startup(1)'
refuse 42501 alpha 'SELECT * FROM pam.tenants'
refuse 42501 alpha 'UPDATE pam.migrations SET version=3'
refuse 42501 alpha 'INSERT INTO pam.events DEFAULT VALUES'
refuse 42501 alpha 'DELETE FROM pam.outbox'
refuse 42501 alpha 'SELECT * FROM pam.dispatch_ledgers'
refuse 42501 alpha 'SELECT * FROM pam.dispatch_bindings'
refuse 42501 alpha 'SELECT * FROM pam.dispatch_events'
refuse 55000 admin -c 'DELETE FROM pam.dispatch_events'
refuse 55000 admin -c 'TRUNCATE pam.dispatch_bindings, pam.dispatch_events, pam.dispatch_import_rows'

request=00000000-0000-4000-8000-000000000001
call=00000000-0000-4000-8000-000000000002
one=00000000-0000-4000-8000-000000000003
two=00000000-0000-4000-8000-000000000004
open="SELECT pam.open_run('$request','pam-test',repeat('a',64))"
run=$(alpha "$open")
expect "$run" "$(alpha "$open")"
refuse P0002 alpha "SELECT pam.open_run('$request','other',repeat('a',64))"
refuse 23514 alpha "SELECT pam.open_run('$request','pam-test','bad')"
beta "$open" >/dev/null
enqueue="SELECT pam.enqueue('$run','$call',repeat('b',64))"
refuse 23503 beta "$enqueue"
alpha "BEGIN; $enqueue; ROLLBACK" >/dev/null
expect 0 "$(alpha 'SELECT count(*) FROM pam.events')"
expect 0 "$(alpha 'SELECT count(*) FROM pam.outbox')"

# Two independent clients submit the same intent.
alpha "$enqueue" >"$scratch/a" & first=$!
alpha "$enqueue" >"$scratch/b" & second=$!
wait "$first"
wait "$second"
delivery=$(cat "$scratch/a")
expect "$delivery" "$(cat "$scratch/b")"
refuse P0002 alpha "SELECT pam.enqueue('$run','$call',repeat('c',64))"
expect 1 "$(alpha 'SELECT count(*) FROM pam.events')"
expect 1 "$(alpha 'SELECT count(*) FROM pam.outbox')"
expect 0 "$(beta 'SELECT count(*) FROM pam.events')"
expect 0 "$(beta 'SELECT count(*) FROM pam.outbox')"
expect 0 "$(beta "SELECT count(*) FROM pam.runs WHERE run_id='$run'")"
refuse 55000 admin -c 'DELETE FROM pam.events'
refuse 55000 admin -c "UPDATE pam.events SET state='lost'"
refuse 55000 admin -c 'TRUNCATE pam.events'
refuse P0002 beta "SELECT pam.lease('$delivery','$one',30)"
refuse 22023 alpha "SELECT pam.lease('$delivery','$one',301)"

# Race two workers and require exactly one valid fence and one rejected claim.
claim() {
    local output
    if output=$(alpha "SELECT pam.lease('$delivery','$1',1)" 2>&1); then
        expect 1 "$output"
        echo won
    elif [[ "$output" == *" P0002: "* ]]; then
        echo lost
    else
        echo "$output" >&2
        exit 1
    fi
}
claim "$one" >"$scratch/a" & first=$!
claim "$two" >"$scratch/b" & second=$!
wait "$first"
wait "$second"
expect "lost won " "$(sort "$scratch/a" "$scratch/b" | tr '\n' ' ')"
owner=$(alpha 'SELECT holder FROM pam.outbox')
alpha 'SELECT pg_sleep(1.1)' >/dev/null
refuse 55000 alpha "SELECT pam.begin_attempt('$delivery','$owner',1)"
expect 2 "$(alpha "SELECT pam.lease('$delivery','$owner',30)")"
refuse 55000 alpha "SELECT pam.begin_attempt('$delivery','$owner',1)"
begin="SELECT pam.begin_attempt('$delivery','$owner',2)"
alpha "$begin"
refuse 55000 alpha "$begin"
finish="SELECT pam.finish_attempt('$delivery','$owner',2,repeat('d',64))"
alpha "$finish"
refuse 55000 alpha "$finish"
refuse P0002 alpha "SELECT pam.lease('$delivery','$owner',30)"
expect queued,leased,leased,in_flight,confirmed \
    "$(alpha "SELECT string_agg(state,',' ORDER BY seq) FROM pam.events")"

# Losing a response or a worker after begin must never re-enable dispatch.
new_delivery="SELECT pam.enqueue('$run',gen_random_uuid(),repeat('b',64))"
lost=$(alpha "$new_delivery")
alpha "SELECT pam.lease('$lost','$one',1); SELECT pam.begin_attempt('$lost','$one',1)" >/dev/null
alpha 'SELECT pg_sleep(1.1)' >/dev/null
refuse 55000 alpha "SELECT pam.finish_attempt('$lost','$one',1,NULL)"
refuse P0002 alpha "SELECT pam.lease('$lost','$two',30)"
uncertain=$(alpha "$new_delivery")
alpha "SELECT pam.lease('$uncertain','$one',30); SELECT pam.begin_attempt('$uncertain','$one',1)" >/dev/null
alpha "SELECT pam.finish_attempt('$uncertain','$one',1,NULL)"
expect unknown "$(alpha "SELECT state FROM pam.outbox WHERE delivery_id='$uncertain'")"
refuse P0002 alpha "SELECT pam.lease('$uncertain','$two',30)"

await_marker() {
    local deadline=$((SECONDS + 90))
    while [[ ! -f "$socket/$1" ]]; do
        if (( SECONDS >= deadline )); then
            echo "timed out waiting for sidecar marker $1" >&2
            exit 1
        fi
        sleep 0.2
    done
}
if [[ $sidecar == 1 ]]; then
    touch "$socket/ready"
    await_marker verified
fi
admin -c "INSERT INTO pam.migrations VALUES (3,'future')"
refuse 55000 db tenant_a pam_manager -f core/migrations/startup.sql
refuse 55000 alpha "$open"
if [[ $sidecar == 1 ]]; then
    touch "$socket/future"
    await_marker rejected
fi
echo 'manager database verified'
