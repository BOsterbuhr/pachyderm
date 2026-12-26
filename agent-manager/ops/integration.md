# Run and verify the integrated pilot

Use this guide after the `pam-vm` gateway is registered and running and the pachd port forward is active. The pilot answers one question about a synthetic staging change. Can the cart service grow from three replicas to five within quota? **HOLD is the expected decision.** The review can complete successfully while the proposed change stays blocked.

The pilot creates real OpenShell microVMs and writes to Pachyderm. A packaged Python fixture chooses the actions. It never calls a model, reads a real staging deployment or changes replica counts. The [harness demo](../harness/README.md) uses simulated PFS and PPS instead.

## Before running

Run commands from `agent-manager/harness` with Python 3.11 or later. Set `RUNTIME` to the absolute path of the private directory used at gateway startup. Use one operator and one writer on a dedicated disposable installation.

- Confirm that `$RUNTIME/os10/bin/openshell` and the gateway and VM driver are version 0.1.10. The pilot uses `$RUNTIME/home` for the local mTLS registration named `pam-vm`, workspace `default`.
- Confirm that `$RUNTIME/bin/pachctl` and pachd are version 2.12.2. Verify the cluster, namespace and forwarded service independently. The pilot always connects to `grpc://127.0.0.1:30650`. A matching version cannot identify a cluster.
- **Pachyderm authentication is disabled** in [pilot-values.yaml](pilot-values.yaml). Anyone with network access to pachd, including other pods, can bypass the host's checks. Keep the forward on loopback. Use synthetic data only.
- The worker hostname must match the node holding the local storage. The examples use `desktop-worker`. Keep the same node for both commands. The [pilot](../harness/pach_harness/pilot.py) pins the guest Python image and the BusyBox transform by digest.

## Start a new case

This step creates a private case directory, a Pachyderm project, repositories, commits, a pipeline and jobs. Each turn creates a fresh sandbox and checks its removal from the gateway inventory before applying the requested operation. Keep the printed project name for readback.

```sh
umask 077
: "${RUNTIME:?Set RUNTIME to the existing absolute runtime path}"
PROJECT="pam-$(python3 -B -c 'import secrets; print(secrets.token_hex(6))')"
CASE="$RUNTIME/$PROJECT"
printf 'Project %s\n' "$PROJECT"
python3 -B -m pach_harness.pilot \
  --runtime "$RUNTIME" --project "$PROJECT" --node desktop-worker
```

Watch for numbered turns followed by `Simulated CHG-1842 review - HOLD`. The two additional replicas need 500m CPU and the fixture has 400m free. The 100m shortfall is a synthetic finding. It says nothing about available worker resources.

Open `$CASE/Pachyderm-Live-Console.html` locally and compare with `$CASE/snapshot.json`. Expect six completed agents, 26 turns with 26 distinct sandbox receipts, three reports and three successful `review-notes` jobs. Coordinator delegates to Scope, Capacity and Recovery. Scope delegates to Ticket and Snapshot. Capacity, Recovery and Coordinator each publish a report.

The host binds the active agent. Reads cover its own work and descendants. Siblings cannot read each other's evidence. Each writer can publish only its own `evidence-aN` report at `/report.md` and request processing of its own commit. The host reads back the bytes, computes counts and a digest, and publishes a packet to `tasks`. PPS copies `/task.json` to the output. A successful job establishes packet transport and lineage. The fixture makes the quota decision.

## Read back the commits independently

After the pilot exits, keep pachd reachable. Run this separate, read-only process with the **original** project name. It needs the case directory and the port forward. It does not need the gateway or a running pilot.

```sh
python3 -B -m pach_harness.reconcile \
  --runtime "$RUNTIME" --project "$PROJECT" --node desktop-worker
```

Compare the JSON with `snapshot.json` before accepting the case.

| Readback field | Expected match |
| --- | --- |
| `run_id`, `project` | The same run and project as the snapshot |
| `spec_commit` | The spec commit in all three jobs |
| `verified_reports` | The three `source_commit` values in `jobs` |
| `verified_jobs` | The three job IDs in `jobs` |

The observer checks recorded commits, hashes, task ownership, pipeline revision, job results and output provenance. Its scope is `recorded bindings only`. An interrupted run can leave a valid subset. Missing IDs still require investigation even if the command exits successfully. Readback never publishes, finishes an open commit, changes the call journal or authorizes a retry.

## Sign and verify offline

Use a trusted `openssl` executable and the [archive custody instructions](archive.md). Review the plaintext first. Transfer only the approved `snapshot.json` to the signer. On that host, set `SNAPSHOT` to the copy, `SIGNER` to the dedicated private PEM and `BUNDLE` to a new directory path under an existing private parent.

```sh
python3 -B -m pach_harness.archive export "$SNAPSHOT" "$BUNDLE" \
  --signing-key "$SIGNER"
```

Copy the entire bundle to the offline reviewer. Set `BUNDLE` to the received directory, `TRUST` to the independently obtained public PEM and `REVIEW` to a new HTML path outside the bundle. Keep both keys outside the bundle.

```sh
python3 -B -m pach_harness.archive verify "$BUNDLE" \
  --trusted-key "$TRUST" --console "$REVIEW"
```

Check the expected run ID, `integrity: verified`, `completeness: complete` and an empty `gaps` list before opening the regenerated page. Exit 1 indicates gaps. Exit 2 means the operation failed. Signing protects the exported bytes. The bundle excludes the databases and independent readback, and `target_effect` remains `unknown`.

## Persistence and recovery

Keep the project and case directory private and intact. The operator records contain plaintext. A successful run leaves the project and its storage in place.

| Local record | What persists |
| --- | --- |
| `tree.db` | SQLite stores the latest run state and ordered events. Each accepted turn updates both in one transaction with a version check. The pilot's local turn lease lasts 900 seconds. |
| `calls.db` | A separate SQLite journal records intent before provisioning, sandbox execution, evidence writes, task publication and waits. Matching repeated call IDs can reuse a completed receipt. Unresolved intents and unknown outcomes block redelivery. |
| `calls.json` | Delivery metadata without message bodies, exported when the turn loop exits. Early failure or a crash can leave it absent. |
| `binding-*.json` | A record written before each upload binds the turn and actor to the project, pipeline spec, repo, commit, size and digest. These records enable readback after exit. |

The two databases are mutable. No transaction spans them and external services. A remote operation can finish before its receipt or checkpoint is saved. The journal covers selected calls and cannot guarantee exactly-once execution. There is no automatic pilot resume.

| Symptom | Operator action |
| --- | --- |
| Gateway probe fails or a sandbox remains pending | Check the dedicated home, local mTLS registration and VM driver. After the original process stops, follow [OpenShell recovery](openshell.md) for the exact pending identity. Inventory removal cannot attest to disk erasure. |
| Project or directory exists | Preserve it. For a separate authorized exercise, rerun the new case block to generate a fresh project. Never reuse a previous case as a retry. |
| Lost reply, unknown outcome, missing binding or incomplete readback | Keep the case on hold. Check the original forward, worker scheduling and [Pachyderm receipts](pachyderm.md). Repeat readback against the original IDs only. Never substitute a branch head or republish the task to fill a gap. |
| Missing final snapshot | Preserve the databases, binding files and gateway records. Investigate the last completed turn. Do not sign a substitute simulation. |

For an offline rehearsal, run the following from `agent-manager/harness`. The tests use simulated services and disposable signing material. They cannot validate a live deployment.

```sh
python3 -B -W error -m unittest discover -s tests -p test_pilot.py
python3 -B -W error -m unittest discover -s tests -p test_reconcile.py
python3 -B -W error -m unittest discover -s tests -p test_archive.py
```
