# M07 local MCP transport

For native Pachyderm pipelines, use the [OpenShell agent tools](mcp-agents.md) with `./pam mcp`. This page covers the original simulated actor transport.

The [stdio adapter](../harness/pach_harness/mcp_adapter.py) runs a simulated
tree for one preauthorized actor. The trusted Python launcher opens the
[HostAdapter](../harness/pach_harness/host_adapter.py) with its own manager,
goal, admission key, Store, Journal and verifier. Once admitted, the launcher
calls `pach_harness.mcp_adapter.serve(host)` on private binary stdin and stdout.
The caller must keep both pipes private and enforce process timeouts. There is
no default identity, authentication through command-line flags or network listener.

## Exchange

This bounded profile implements the [2025-06-18 lifecycle](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle),
[stdio framing](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)
and [tool messages](https://modelcontextprotocol.io/specification/2025-06-18/server/tools).
It offers only tools. To accept the offered protocol version, the host sends
the initialized notification. Use one UTF-8 JSON object per line and a new
RPC ID for each request. For a fresh coordinator, a synthetic exchange starts
with these three client messages, awaiting the initialize response first.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"pilot","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
```

Discovery rechecks the caller's authority and returns available schemas plus
`result._meta["pachyderm.io/turn"]` with the catalog version, checkpoint
and coverage. The trusted host records the version and checkpoint, assigns
a stable call ID and persists the entire proposed call before delivery.
It supplies this metadata outside model input. For example, if discovery
returned version `pach_harness.tree.v1` and checkpoint zero, the host can send

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"spawn_agent","arguments":{"args":{"name":"Capacity","task":"Review quota"},"reason":"Check synthetic capacity."},"_meta":{"pachyderm.io/turn":{"version":"pach_harness.tree.v1","checkpoint":0,"call_id":"review-1"}}}}
```

Read the receipt from `structuredContent` or its text copy. Rediscover tools on
each new turn. The host must separately admit a child when it owns the turn.
Only explicit calls appear in the journal. Delegation internal to another
runtime remains unobserved.

## Recovery and verification

If a reply is lost, reconnect to the same actor, admission and both ledgers.
Use a fresh RPC ID with identical parameters. A stored receipt can be returned
after reauthorization. Changed arguments, stale calls with a fresh call ID,
a foreign principal and revoked access are denied. A tool refusal returns
`isError: true`. For unavailable or uncertain results, hold the operation
and reconcile the journal before proceeding. Never assign a new call ID to
an unresolved effect.

The session ends at EOF, 1,024 frames or the first unterminated or oversized
line. The input limit is 128 KiB per frame including the newline. Batch requests,
pagination, optional metadata and extensions outside this profile are unsupported.

From `harness/`, run the following offline check.

```sh
python3 -B -S -W error -m unittest discover -s tests -p 'test_mcp_adapter.py'
```

The [fixture](../harness/tests/test_mcp_adapter.py) exercises real subprocess
pipes and a second host reading the same local ledgers. It grants no live PFS,
PPS, model or target access. A separately authenticated host, independent
recovery watermark and live transport qualification remain open. To disable
the adapter, close its pipes and retain both ledgers for reconciliation.
