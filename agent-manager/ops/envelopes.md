# Manager v1 messages

[OpenAPI 3.1](../api/openapi.yaml) defines five POST operations for the local simulation. The [generated Python client](../api/client.py) takes a host-supplied transport. The step operation supports an in-process binding to HostAdapter. The [loopback mTLS listener](tool-service.md) serves only the step operation, either for a standalone simulation or for a [companion run](controlled-steps.md). The other four operations remain contracts here. No external action is enabled. The existing Pachyderm v2 API, CLI formats, archive format and tree tool contract stay unchanged.

| Method | Request data | Successful response data |
| --- | --- | --- |
| run | Public goal and shared turn budget. Use the stable call ID as the admission key in the authenticated scope. | Run ID and current checkpoint |
| step | Run ID, checkpoint, tree version and one scoped HostAdapter call | Run ID, next checkpoint and a result tagged with the same tool name |
| action | Run ID and the exact synthetic CHG-1842 scale proposal from SimulatedGrants | Pending proposal digest and unknown target effect. This conveys no approval. |
| artifact | Run ID and a simulation commit handle such as c1 | Matching handle, owner, path and digest. File content requires a scoped pfs_get step. |
| export | Run ID. The trusted operator selects custody, destination and signing key. | Signed archive report, coverage gaps and unknown target effect. Verify the archive independently. |

The outer version is `pach_harness.manager.v1`. The path is `/manager/v1/` followed by the method. Every request carries an operation, a stable call ID and typed data. Keep the same call ID and identical data when recovering a known committed step. The host supplies a distinct delivery ID for every response, including errors. The client checks correlation, status, result shape and relevant handles. The receiving host owns uniqueness across deliveries. Credentials, tenant, project and acting principal stay outside these messages.

## Offline example

From the repository root, run this example using the [retained v1 fixtures](../api/fixtures/v1.json). The transport accepts a path and UTF-8 request bytes and returns an integer status and UTF-8 response bytes.

```sh
PYTHONPATH=harness python3 -B -S - <<'PY'
import json
from pathlib import Path
from api.client import Client

example = json.loads(Path("api/fixtures/v1.json").read_bytes())["operations"]["step"]

def transport(path, body):
    assert path == "/manager/v1/step" and json.loads(body) == example["request"]
    return 200, json.dumps(example["response"]).encode()

request = example["request"]
reply = Client(transport).step(call_id=request["call_id"], data=request["data"])
print(reply["data"]["outcome"])
PY
```

A trusted test host can instead pass the step bytes to `pach_harness.envelopes.host_step(adapter, body, delivery_id=...)`. Choose the adapter and a fresh 32-character lowercase hexadecimal delivery ID on the host. In standalone mode, the private journal assigns its own delivery ID. A companion run records the response delivery ID in the control database. HostAdapter rechecks the actor's authorization on every invocation, including a cached reply. The binding returns success bytes and propagates local exceptions to its trusted caller. The step listener maps failures to the fixed error messages below and keeps internal exceptions private.

## Error handling

| Status | Code | Handling |
| --- | --- | --- |
| 400 | invalid_request | Reject the malformed request before execution. |
| 403 | permission_denied | Stop and recheck current authority. |
| 409 | conflict | Reconcile a stale checkpoint or a call ID already bound to different inputs. |
| 422 | tool_rejected | Inspect the refused tool operation. |
| 503 | outcome_unknown | Hold for independent reconciliation. Never submit under a new ID. |

The client raises `ManagerError` for a correlated error and `ProtocolError` for an invalid message, including duplicate keys, unexpected fields, mismatched versions, wrong status codes and messages exceeding 1 MiB. Transport exceptions propagate. The client makes one call and performs no automatic retry. A timeout or invalid response leaves execution uncertain. Keep redirect and retry behavior disabled in the supplied transport.

## Compatibility and regeneration

`read_event(run_id, raw)` accepts a versioned event or the original public tree event with the host's run ID. It checks shape only. For signed evidence, verify the stored bytes before interpreting events. Historical snapshots remain unchanged.

[The generator](../api/generate.py) uses the local tool catalog and the fixed Scale fields. The OpenAPI file uses JSON syntax, a YAML 1.2 subset, so the runtime can load it with the standard library. Keep the generated document, client and harness together. Regeneration leaves the historical fixtures untouched. Introduce an incompatible shape under a new version and retain the v1 reader and fixtures.

```sh
python3 -B -S -W error api/generate.py
python3 -B -S -W error api/generate.py --check
cd harness
python3 -B -S -W error -m unittest tests.test_envelopes tests.test_host_adapter tests.test_catalog tests.test_grants tests.test_archive
```
