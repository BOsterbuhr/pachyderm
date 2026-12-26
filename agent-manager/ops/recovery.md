# Recover a synthetic dispatch

This local pilot writes to Kubernetes and Pachyderm and retains a SQLite ledger across pod replacements. A single OpenShell microVM checks synthetic capacity. No model or staging system is contacted. The [unsigned sample results](../evidence/recovery.json) cover both pod replacement and host resumption.

**If a claim may have been consumed and there is no trusted result, hold the case and do not retry.** A new run creates a different dispatch.

## Start the prepared pilot

Use the [dedicated installation](../README.md) with one operator, Python 3.11+, OpenSSL, Pachyderm 2.12.2, OpenShell 0.1.10 and dynamic storage. Verify the `docker-desktop` context, `pam-e237-pilot` namespace and release, and `desktop-worker` node. From the Agent Manager root in each terminal, set `RUNTIME` to the same absolute, operator-owned directory with mode 700. Leave loopback port 18443 free.

In the first terminal, resume the paused release and keep the pachd forward running on `127.0.0.1:30650`.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" resume
sh ops/pilot-cluster.sh "$RUNTIME" forward
```

In the second terminal, leave the VM gateway running.

```sh
sh ops/start-vm.sh "$RUNTIME"
```

In the third terminal, register or check `pam-vm`. Run all Python commands below from `harness`.

```sh
sh ops/start-vm.sh "$RUNTIME" register
cd harness
```

## Run the full exercise

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only
```

Set the shell variable `PROJECT` to the name printed after `Synthetic project` (`pam-d-` plus ten hex digits). Older [disposable dispatch](dispatch.md) cases lack the retained ledger.

Expect exit 0 and `Two replacements, one claim and one immutable result`. Check `$RUNTIME/$PROJECT/verified.json` for three distinct pod UIDs and one reservation, delivery, claim and completion for the primary tenant despite a dropped completion reply. Observer status moves from `unknown / hold` to `recorded / review`. The capacity decision stays `HOLD` because the task needs 500m CPU and has 400m free.

## Recover a case

Confirm the previous process and dispatch pod have stopped. Restore and resume create temporary resources and reconnect to the original PVC with fresh manager-only access.

**Restore a recorded result.** Keep `volume.json`, `binding.json`, `release.json` and the trusted `execution.json` under `$RUNTIME/$PROJECT`. Restore inspects first and can submit the saved completion for a matching consumed claim. It never claims or executes work.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --restore "$PROJECT"
```

**Stop a new case before claim.** Run once. Wait for exit 0 and `Stopped before claim`. Set `PROJECT` to the new name.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --stop-after-release
```

**Resume only this unclaimed release.** Leave the PPS pipeline stopped. Resume refuses an existing `execution.json`. It rechecks the pinned PPS job, input, revision, receipt and unclaimed delivery before executing once. A missing file alone cannot establish safety.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --resume-released "$PROJECT"
```

Both recovery modes print `Recovered the recorded completion with fresh credentials` on success. For uncertain outcomes, preserve all records and investigate the original job, claim and sandbox. Never remove a journal to enable execution.

## Check the isolation boundary

The dispatch service uses mutual TLS. A peer tenant shares the project, dispatch and attempt IDs but has a distinct synthetic input and reservation. It never receives a delivery. The full exercise checks tenant, project and role denials and observer revocation. Native Pachyderm, PFS and S3 isolation remain unverified.

With pachd forwarded, run the native preflight separately. Authentication is disabled here. Expect **exit 1**, status `blocked` and reason `auth_inactive`. Investigate any other failure. Use synthetic data only.

```sh
python3 -B -S -W error -m pach_harness.pach_auth --runtime "$RUNTIME" --project "$PROJECT"
```

Optional observer access lasts only while the full exercise forwards `127.0.0.1:18443` and the grant remains valid. In another terminal under `harness`, use the same `RUNTIME` and `PROJECT` and set `OBSERVER_DIR` to the authorized temporary `reviewer` TLS directory. Exit 2 means inspection failed. Hold the case.

```sh
python3 -B -S -W error -m pach_harness.dispatch_review --directory "$OBSERVER_DIR" \
  --tenant synthetic --project "$PROJECT" --case "$RUNTIME/$PROJECT"
```

## Retain evidence and pause

Normal cleanup removes the dispatch forward, pod, Service, code and policy ConfigMaps, two Secrets and temporary certificates. The stopped pipeline, project, private host records and **128Mi ReadWriteOnce PVC** named `<project>-ledger` remain. The PVC can survive a failed launch. It is not a backup. Check the PVC UID and ledger ID against `volume.json`. Investigate missing or changed identities and leftover resources manually. Follow [OpenShell recovery](openshell.md) for pending sandboxes. Never delete by prefix.

Once idle, stop the two foreground processes with Ctrl+C. From the Agent Manager root, inspect status and confirm the dispatch worker has zero desired and actual replicas before pausing. Resolve any unfamiliar workers first.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" status
sh ops/pilot-cluster.sh "$RUNTIME" pause
sh ops/pilot-cluster.sh "$RUNTIME" status
```
