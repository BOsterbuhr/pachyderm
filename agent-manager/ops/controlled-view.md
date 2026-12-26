# Follow a companion run in the read-only Console

The viewer follows one [companion-controlled simulation](controlled-steps.md).
An operator selects the tenant, project, root run ID and revision at startup.
The viewer reads the existing ledger without starting tools or connecting to
a cluster. Use [the native viewer](view-service.md) for the separate Pachyderm pilot.

## Start the listener

Bind a root using the companion example first. In another terminal at the
Agent Manager repository root, set `PRIVATE`, `RUN_ID` and `REVISION` to
the values from that exercise. Use Python 3.11+ and OpenSSL. Create a
separate disposable certificate authority and a single observer identity.
Keep the directory, policies and keys private.

```sh
umask 077
: "${PRIVATE:?}" "${RUN_ID:?}" "${REVISION:?}"
PYTHONPATH=harness python3 -B -S - "$PRIVATE" <<'PY'
import json, sys
from pathlib import Path
from pach_harness.dispatch_demo import certificates

directory = Path(sys.argv[1]) / "viewer"
directory.mkdir(mode=0o700)
clients = {"reader": ("pilot", "review", "observer")}
pins = certificates(directory, "review", principals=clients)
grant = dict(sha256=pins["reader"], role="observer", tenant="pilot", project="review")
with (directory / "policy.json").open("x") as out:
    json.dump(dict(schema=1, principals=[grant]), out)
PY
PYTHONPATH=harness python3 -B -S -m pach_harness.controlled_view \
  --control-db "$PRIVATE/control.db" --run-id "$RUN_ID" --revision "$REVISION" \
  --tenant pilot --project review --tls-dir "$PRIVATE/viewer/service" \
  --identity-policy "$PRIVATE/viewer/policy.json" --port 18449
```

Use a dedicated local browser profile with the test CA and the reader's
client certificate and key to open the [local Console](https://127.0.0.1:18449/).
Keep the CA signing key, control credentials and database out of the browser.
The page shows agent assignments, public explanations, results and simulated
file and job references. File contents are withheld. Use only synthetic text
suitable for the reviewer.

## Check progress and revocation

From another terminal with the same `PRIVATE`, request events directly.

```sh
: "${PRIVATE:?}"
reader="$PRIVATE/viewer/reader"
read_events() {
  curl --silent --show-error --write-out '\nHTTP %{http_code}\n' --noproxy '*' --cacert "$reader/ca.crt" \
    --cert "$reader/tls.crt" --key "$reader/tls.key" \
    "https://127.0.0.1:18449/events$1"
}
read_events '?after=0'
read_events '?after=0&q=Capacity'
read_events '?after=3'
```

After the three example calls, expect version 3, a match for Capacity and
an empty final page. Use `next` as the next `after` until it equals `version`.
The cursor advances over up to 32 events including nonmatches. Use public
search terms only. A future cursor, scope override or mutation is denied.

Each event page includes the current `control_state`. The HTML page labels
the state at page load. It checks access every 15 seconds while visible
and reloads when the checkpoint changes. Hiding the tab conceals the
review and cancels a pending poll. Returning to the tab requires a fresh
access check. A hold or suspension can occur without advancing the
checkpoint. Reload to see the latest state. Authorized observers can still
inspect held and suspended runs.

To revoke the example reader, replace the dedicated policy atomically
with an empty grant list. The next poll should return HTTP 403 even with
the current cursor. A previously saved copy remains readable.

```sh
umask 077
: "${PRIVATE:?}"
pending=$(mktemp "$PRIVATE/viewer/policy.XXXXXXXX")
printf '%s\n' '{"schema":1,"principals":[]}' > "$pending"
mv "$pending" "$PRIVATE/viewer/policy.json"
read_events '?after=3'
```

Stop the listener with Ctrl-C and dispose of temporary browser credentials
and keys. Keep the companion ledger private for recovery.
