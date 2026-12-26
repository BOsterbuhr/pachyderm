# Recover a synthetic dispatch

This local pilot writes to Kubernetes and Pachyderm and retains a SQLite ledger across pod replacements. A single OpenShell microVM checks synthetic capacity. No model or staging system is contacted. The [unsigned sample results](../evidence/recovery.json) cover both pod replacement and host resumption.

**If a claim may have been consumed and there is no trusted result, hold the case and do not retry.** A new run creates a different dispatch.

## Start the prepared pilot

Use the [dedicated installation](../README.md) with one operator, Python 3.11+, OpenSSL, Pachyderm 2.12.2, OpenShell 0.1.10 and dynamic storage. Verify the `docker-desktop` context, `pam-e237-pilot` namespace and release, and `desktop-worker` node. From the Agent Manager root in each terminal, set `RUNTIME` to the same absolute, operator-owned directory with mode 700. Leave loopback port 18443 free.

Follow [native authentication startup](native-auth.md) to resume the prepared release and leave both loopback forwards running. The examples below use `--native` for new projects and unclaimed releases. It grants a temporary robot project write access for provisioning or repository read access for resumption. The host removes the grants and revokes the session on normal exit. Keep `--synthetic-only` in every mode.

For execution, leave the VM gateway running in another terminal. A recorded completion needs neither the VM nor a native Pachyderm session.

```sh
sh ops/start-vm.sh "$RUNTIME"
```

In a separate terminal, register or check `pam-vm`. Run all Python commands below from `harness`.

```sh
sh ops/start-vm.sh "$RUNTIME" register
cd harness
```

## Run the full exercise

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --native
```

Set the shell variable `PROJECT` to the name printed after `Synthetic project` (`pam-d-` plus ten hex digits). Older [disposable dispatch](dispatch.md) cases lack the retained ledger.

Expect exit 0 and `Two replacements, one claim and one immutable result`. Check `$RUNTIME/$PROJECT/verified.json` for three distinct pod UIDs and one reservation, delivery, claim and completion for the primary tenant despite a dropped completion reply. Observer status moves from `unknown / hold` to `recorded / review`. The capacity decision stays `HOLD` because the task needs 500m CPU and has 400m free.

## Recover a case

Confirm the previous process and dispatch pod have stopped. Restore and resume create temporary resources and reconnect to the original PVC with fresh manager-only access.

**Restore a recorded result.** Omit `--native` for `--restore`. Restore requires `volume.json`, `binding.json`, the full `release.json` and a trusted `execution.json` under `$RUNTIME/$PROJECT`. It inspects first and can submit the saved completion for a matching consumed claim. It never claims or executes work.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --restore "$PROJECT"
```

**Simulate a lost release reply.** Run once for a new case. The host saves the verified PPS evidence in `intent.json` before requesting release. The exercise discards the reply after the ledger commits the delivery, then stops before writing `release.json` or claiming the delivery. Expect `Stopped after losing the release reply. Resume explicitly.` and exit 0. Set `PROJECT` to the new name.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --native --stop-after-release
```

**Resume an unclaimed release.** Leave the PPS pipeline stopped. Resume uses `release.json` when present. Only if that file is absent can it use `intent.json`. An invalid release record blocks recovery.

In either case the ledger must show the exact matching `released` state with one reservation, one delivery and zero claims. Resume rejects `reserved` or `claimed` work and any existing `execution.json`. It rechecks the pinned PPS job, input, revision and receipt, saves any recovered `release.json` durably, then claims and executes once.

```sh
python3 -B -S -W error -m pach_harness.recovery_demo --runtime "$RUNTIME" --synthetic-only --native --resume-released "$PROJECT"
```

Both recovery modes save the first confirmed completion in `readback.json` and print `Recovered the recorded completion with fresh credentials` on success. Subsequent readbacks must match the original exactly, including the sandbox ID. If records disagree or the outcome is uncertain, hold the case, preserve all records and investigate the original job, claim and sandbox. Never remove a journal to enable execution.

## Check the isolation boundary

The dispatch service uses mutual TLS. A peer tenant shares the project, dispatch and attempt IDs but has a distinct synthetic input and reservation. It never receives a delivery. The full exercise checks tenant, project and role denials and observer revocation. The [native session checks](native-auth.md) separately exercise two OIDC users and PFS and S3 reads. Foreign project and repository metadata can remain visible even when file reads are denied.

Optional observer access lasts only while the full exercise forwards `127.0.0.1:18443` and the grant remains valid. In another terminal under `harness`, use the same `RUNTIME` and `PROJECT` and set `OBSERVER_DIR` to the authorized temporary `reviewer` TLS directory. Exit 2 means inspection failed. Hold the case.

```sh
python3 -B -S -W error -m pach_harness.dispatch_review --directory "$OBSERVER_DIR" \
  --tenant synthetic --project "$PROJECT" --case "$RUNTIME/$PROJECT"
```

## Retain evidence and pause

Normal cleanup removes the dispatch forward, pod, Service, code and policy ConfigMaps, two Secrets and temporary certificates. The stopped pipeline, project, private host records and **128Mi ReadWriteOnce PVC** named `<project>-ledger` remain. The PVC can survive a failed launch. It is not a backup. Check the PVC UID and ledger ID against `volume.json`. Investigate missing or changed identities and leftover resources manually. Follow [OpenShell recovery](openshell.md) for pending sandboxes. Never delete by prefix.

Once idle, stop both foreground forwards and any VM gateway you started with Ctrl+C. From the Agent Manager root, inspect status and confirm the dispatch worker has zero desired and actual replicas before pausing. Resolve any unfamiliar workers first.

```sh
sh ops/pilot-cluster.sh "$RUNTIME" status
sh ops/pilot-cluster.sh "$RUNTIME" pause
sh ops/pilot-cluster.sh "$RUNTIME" status
```
