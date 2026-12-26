# Run a capacity review with Node.js

This offline exercise runs a deterministic JavaScript planner against the
[Python host adapter](../harness/pach_harness/host_adapter.py). Use Python 3.11+
and Node.js on your path. The exercise was tested with Node.js 23.11.0.
It needs no npm packages, model endpoint, credentials or live services.

From the Agent Manager root, run both synthetic cases.

```sh
cd harness
python3 -B -S -W error -m second.demo --free-m 400
python3 -B -S -W error -m second.demo --free-m 500
python3 -B -S -W error -m unittest discover -s tests -p test_second_runtime.py -v
```

Each run needs 500m CPU for two additional replicas. Expect **HOLD** with a
100m shortfall in the first case and **PASS** with no spare capacity in the
second. Each run spends nine turns, starts one child and records one simulated
`review-notes` job. The child checks the input commit, reads the output by ID
and compares its SHA-256 report with the source text. A successful review job
can accompany either capacity decision. Both cases perform zero external writes.

## What crosses the process boundary

The [host](../harness/second/demo.py) starts a fresh copy of the packaged
[Node step](../harness/second/step.mjs) with an empty environment for each turn.
It sends one compact UTF-8 JSON object on stdin, limited to 16 KiB. The object
contains the tool contract version, actor name, free CPU, remaining budget,
allowed tool names and the actor's recent tool results.

Node returns one JSON request on stdout with a tool name and its arguments.
The host rejects responses over 4 KiB, extra frames, duplicate keys, unexpected
fields, diagnostics, process failures and turns exceeding five seconds. It
checks the actor's permissions again through the adapter. Tenant, project,
run ID, actor binding, checkpoint and stable call ID stay under host control.
A local subprocess shares the operating system user's privileges. Run only
the packaged fixture.

## Interrupted calls

The demo uses temporary SQLite files and removes them on exit. The
[tests](../harness/tests/test_second_runtime.py) reopen the same checkpoint
and journal files to simulate restart. If a response was lost after the
receipt was saved, redelivering the original turn returns the same child ID
without running Node again. A missing receipt, conflicting submission or
cancelled checkpoint stops the exercise. Preserve both stores and the original
turn for investigation in any persistent integration.

## Qualification limits

B33 remains partial. This checks the explicit tool calls in one scenario,
including refusal, replay and recovery. Authentication is synthetic. No model,
OpenShell sandbox, native PFS or PPS service, independent archive or deployment
is exercised. Private delegation inside another runtime is invisible.
The [full qualification sequence](../planning/isolation-gates.md) and B30
remain open. Passing these tests alone does not establish framework support.
