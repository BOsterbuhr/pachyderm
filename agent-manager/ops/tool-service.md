# Manager v1 step service

The trusted host uses the [generated client](../api/client.py) to call `POST /manager/v1/step` on a separate loopback mTLS process. Each listener serves one bounded simulation. The standalone listener uses HostAdapter and its ten tree operations. PFS files and PPS jobs in this service are simulated. The listener grants no Pachyderm role, exposes no action route and starts no model.

To use the companion’s run ID, budget and suspension controls, follow [Run a simulated review under companion control](controlled-steps.md). The standalone example below keeps its own case directory.

## Admit a run

Use Python 3.11 or later. Start in the repository root. Prepare a dedicated private directory, server TLS directory and separate client TLS directories for the parent and child. Each TLS directory contains `ca.crt`, `tls.crt` and `tls.key`. Use a dedicated test CA and different leaf keys. The server needs a server-auth certificate with an IP SAN for 127.0.0.1. Each client needs a client-auth certificate with exactly one URI SAN, `spiffe://pam.local/pilot/review/manager` for this example. Keep keys, state and policy files outside Git and out of model prompts.

The operator fixes a tenant, project, admission key, public goal, budget and map from actor IDs to distinct SHA-256 certificate pins. The separate identity policy controls which pins are currently authorized. A certificate needs both its actor assignment and its current manager grant for that scope.

Run the following commands with absolute directory paths in the named variables. The script creates two fresh private files using only client certificates. The listener needs the server TLS directory and configuration files. It never needs a client private key.

```sh
umask 077
: "${PRIVATE:?}" "${SERVER_TLS:?}" "${PARENT_TLS:?}" "${CHILD_TLS:?}"
python3 -B -S - "$PRIVATE" "$PARENT_TLS" "$CHILD_TLS" <<'PY'
import hashlib, json, pathlib, ssl, sys
root, parent, child = map(pathlib.Path, sys.argv[1:])

def pin(folder):
    der = ssl.PEM_cert_to_DER_cert((folder / "tls.crt").read_text())
    return hashlib.sha256(der).hexdigest()

actors = dict(a1=pin(parent), a2=pin(child))
scope = dict(tenant="pilot", project="review")
with (root / "admission.json").open("x") as out:
    json.dump(dict(schema=1, **scope, actors=actors, key="sample-1", goal="Review quota", budget=8), out)
with (root / "policy.json").open("x") as out:
    grants = [dict(**scope, role="manager", sha256=value) for value in actors.values()]
    json.dump(dict(schema=1, principals=grants), out)
PY
PYTHONPATH=harness python3 -B -S -m pach_harness.tool_service \
  --endpoint https://127.0.0.1:18445 --tls-dir "$SERVER_TLS" \
  --identity-policy "$PRIVATE/policy.json" --admission "$PRIVATE/admission.json" \
  --case "$PRIVATE/run" --create
```

The server creates a new private case and prints the run ID when ready. Keep the run ID, admission file, case directory and original host call records. The admission pins one actor per certificate. Configure every actor that will take a turn before launch. The tree allocates a1 to the coordinator, then a2 through a10 in spawn order. A missing grant leaves that actor unable to advance.

## Drive the host

Use another terminal in the repository root. Set RUN_ID to the value printed by the listener and supply the two trusted client directories. This example drives three steps. Only the tool name, arguments and public reason may come from the model. The host controls the run ID, credential, call ID and checkpoint.

```sh
: "${RUN_ID:?}" "${PARENT_TLS:?}" "${CHILD_TLS:?}"
PYTHONPATH=harness python3 -B -S - "$RUN_ID" "$PARENT_TLS" "$CHILD_TLS" <<'PY'
from pathlib import Path
import sys
from pach_harness.tool_client import ToolClient

run, parent, child = sys.argv[1:]
endpoint = "https://127.0.0.1:18445"
root = ToolClient(endpoint, Path(parent), run)
worker = ToolClient(endpoint, Path(child), run)

def step(host, call_id, checkpoint, tool, **args):
    call = dict(name=tool, arguments=dict(args=args, reason="Review synthetic capacity."))
    reply = host.step(call_id=call_id, checkpoint=checkpoint, call=call)
    print(reply["delivery_id"], reply["data"]["outcome"])
    return reply["data"]["checkpoint"]

n = step(root, "spawn", 0, "spawn_agent", name="Capacity", task="Check 500m against 400m free")
n = step(worker, "check", n, "complete", result="HOLD. Short by 100m.")
step(root, "finish", n, "complete", result="HOLD. No deployment.")
PY
```

The service checks the current certificate pin, URI, tenant, project, run and actor before executing or returning a cached step. Remove a grant by atomically replacing the operator policy. Cached replies become inaccessible to that identity on its next request. Changing the admission or mapping requires a new case.

## Restart and recover

Stop the listener with Ctrl-C. Restart with the same arguments and omit `--create`. One local directory lock prevents cooperating listeners from sharing the case concurrently. Keep both SQLite files and the run record together.

Before listening, the service matches each successful receipt in `calls.db` to a consecutive checkpoint in `tree.db`. It checks the original intent, actor, tool and argument digest. A rejected call uses one budget reservation without advancing the checkpoint. Cached deliveries consume neither.

The service reconstructs the simulation in memory from the successful turns. It compares results, events except their timestamps, and the full saved state, including cancelled descendants, completion status, artifact bytes and job outputs. This check makes no external calls and creates no new deliveries. If the records disagree or a charged turn has no receipt, startup stops. Preserve the case for reconciliation. The check cannot detect a coordinated rollback to an earlier consistent pair or authenticate files changed by the trusted operator.

If the host loses a committed reply, repeat only the original call ID, run ID, checkpoint and proposal under the original actor credential. The client makes one request per invocation. Each reply has a fresh delivery ID. The private journal tracks its own delivery IDs and returns the committed receipt on an exact retry. A changed request under the same ID conflicts. Treat `outcome_unknown` as a hold for reconciliation. Never work around uncertainty by changing the call ID. See the [v1 error codes](envelopes.md).

From `harness`, run `python3 -B -S -W error -m unittest tests.test_tool_service tests.test_journal`. The tests use OpenSSL for temporary certificates. They exercise independent rollback of each database, changed receipts and history, process restarts, a discarded reply, an unread response, one child after redelivery, parent and child access, foreign denial and revocation. They require no live cluster.
