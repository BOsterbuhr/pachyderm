# B02 · Check a cold copy of the local pilot

**The synthetic PFS data-plane rehearsal passed. Full cluster recovery stays on hold.** Two quiesced copies of the local pilot each restored in a network-disabled Docker container using PostgreSQL and Pachyderm's own 2.12.2 storage reader. The reader compared nine repository-qualified files across six commit IDs. A fresh container with the same database and no objects had to return a specific missing-chunk error. No identity sessions or workloads were restored. See the [sanitized readback](../evidence/logical-restore.json).

## Repeat the logical data-plane check

The scripts are scoped to this synthetic pilot on Apple silicon, with the Docker Desktop kind node, private runtime, pinned PostgreSQL image and Docker socket at the local desktop path. The chart image is tagged 13.3.0 and reported PostgreSQL 13.6 at runtime. The [operator capture](restore-reader/capture.py) checks the release and deployment, requires zero running workers and finished commits, briefly scales pachd down and brings it back up. It leaves the original data in place. Schedule an exclusive window with all new submissions stopped. Do not run this while another operator is changing the deployment.

1. Start the [pachd loopback forward](native-auth.md) and set `RUNTIME` to the existing private runtime. Run the following from the manager root with Go 1.23.1 or later. Set `PACH_SOURCE` to the local Pachyderm checkout containing tag `v2.12.2`. The build uses the exact release source in a disposable directory outside the checkout because the reader imports internal packages.
2. Verify the container image is cached locally. The trial prohibits pulls, uses a temporary filesystem and exposes no ports. Require a trusted host and protect the terminal. The backup contains storage keys and synthetic principal references. Keep it operator-only.
3. After capture, record the printed private directory name and inventory digest separately. Check pachd readiness and re-establish the forward. A lost scale response or concurrent update requires operator inspection. Do not issue another scale command blindly.

```sh
set -eu
umask 077
test "$(git -C "$PACH_SOURCE" rev-parse 'v2.12.2^{commit}')" = e46c75a205974739a1299c9f6b9c913c0c953680
BUILD=$(mktemp -d "$RUNTIME/reader.XXXXXX")
git -C "$PACH_SOURCE" archive v2.12.2 -- go.mod go.sum src | tar -xf - -C "$BUILD"
mkdir "$BUILD/src/pamrestore"
cp ops/restore-reader/main.go "$BUILD/src/pamrestore/"
(cd "$BUILD" && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -tags=pamrestore -o "$BUILD/reader" ./src/pamrestore)
python3 -B -S ops/restore-reader/capture.py --runtime "$RUNTIME" --quiesce-synthetic-pilot
```

Set `COPY` to the full capture directory path under the private runtime and `INVENTORY` to its independently retained digest. Rehearsal needs no access to the running cluster.

```sh
python3 -B -S ops/restore-reader/rehearse.py --copy "$COPY" --inventory-sha256 "$INVENTORY" --reader "$BUILD/reader"
```

The [rehearsal](restore-reader/rehearse.py) checks inventory bytes, rejects unexpected tar members and rebuilds disposable working copies. The database covers core project records, PFS, storage, and the principal identifiers needed by foreign keys. It excludes login tokens, the OIDC service, PPS scheduling, and deployment metadata values. The PostgreSQL observer is read-only. The [reader](restore-reader/main.go) checks every live object pair for presence and streams the pinned reports and packets through the release storage library. Other files are not individually reconstructed. A local digest check cannot establish independent custody or backup freshness.

## Separate full-cluster procedure

The remaining instructions describe a wider cold backup and independent operator recovery. The [SQLite rehearsal](restore-check.md) and [archive check](archive.md) cover other stores. The independent pachd verifier below requires a separately restored cluster and has only been exercised with fixtures.

## Prepare one recovery point

1. **Record the source.** With the source operator, verify the dedicated Docker Desktop context, namespace and release `pam-e237-pilot`, deployment ID, node, PVC identities, release values and running image digests. Check actual mounts against [pilot-values.yaml](pilot-values.yaml). Select a synthetic `evidence-aN` report from a trusted completed case. Through a scoped authenticated reader, inspect its commit by ID, require a finish time and no error, list the commit root and read its sole `/report.md`. Compare size and SHA-256 with the host's recorded binding. Keep the original identifier and digest outside the cluster.
2. **Fence writes.** Stop admission, schedules, dispatch, broker, model, gateways and external effects. Drain jobs, identify open commits, cancel or hold outstanding attempts and prevent automatic restart. Record the UTC cutoff, active generations, last acknowledged events, consumed grants, revocations, claims, unknown results and archive digests with an independent custodian. Stop client forwards. After confirming all runs ended, the source operator can use `sh ops/pilot-cluster.sh "$RUNTIME" pause` and `status` from the project root. Verify actual pod termination, clean database shutdown and no active mounts or writers, including pachw, workers, GC and any separate manager workloads. The helper alone cannot attest to quiescence. Stop if anything is still writing.
3. **Capture and seal.** At that same stopped point use the storage operator's cold-copy facility to capture the complete PostgreSQL 13 and etcd 3.5.12 persistent volumes, plus the full `/var/pam-e237-pilot/pachd` directory on the `desktop-worker` node. That path is inside the Kubernetes node. Preserve file metadata, versions and permissions. PostgreSQL holds the PFS references and chunk key material. Both pachd and pachw use the node-local objects. Copying a SQL dump or keeping a native snapshot ID alone leaves storage dependencies. Record the separate dispatch PVC, private journals, required recovery keys, issuer state and signed archive under appropriate access controls. Keep original secrets out of the verification inputs.
4. **Verify the backup.** Keep originals sealed off-cluster. Inventory each component with source identity, cut time, generation, byte count and digest. Compare every copy against the original under independent custody before use. Hash the exact inventory file, then bind its digest to the source report manifest below. Keep the resulting manifest hash independently. A failed or mixed capture requires a new coordinated cutoff.

## Restore into isolation

Use a separate disposable cluster and trusted host with no route to the source or external targets. Review the destination context, namespace, release, volumes and node path with a second operator. Create fresh volumes and a separate local path shared by the destination pachd and pachw. Never attach a source PVC, reuse the source directory, or point a restore tool at a running source.

Restore working copies with compatible PostgreSQL and etcd tooling while services are stopped. Prepare the same Pachyderm 2.12.2 build and storage settings with a **fresh deployment ID** from the destination release. Keep the original data intact. Reject a reused deployment ID. Do not edit PFS tables or regenerate chunk keys. Block workload creation, egress and all external clients before startup. Keep PPS workers, manager writers, brokers and schedulers fenced even if old tasks become runnable. Bring up the isolated storage services and pachd only after reviewing those controls. pachd can change its working copy during startup. Preserve the sealed backup separately.

Treat restored tokens, signing keys, sessions, grants and provider settings as stale. In isolation, rotate or invalidate copied credentials, reconcile revocations against the independent record, and verify old access fails. Require active native auth. Provision a fresh short-lived `robot:pam-...` with only the sampled repo's reader grant. Never use the source administrator or pass credentials to a worker. If a fresh authenticated reader or effective isolation cannot be established, leave the copy offline.

## Read back one report

On the restore-only host, make an operator-owned private directory outside the restored volumes and Git. Each input is a separate regular JSON file of at most 4096 bytes, mode 400 or 600, with no links or extra fields.

| File | Required fields and authority |
| --- | --- |
| `source.json` | Source custodian supplies `source_deployment_id`, `inventory_sha256`, `project`, `repo`, `commit`, `path`, `size` and `sha256`. Use the original `pam-...` project, `evidence-a1` through `evidence-a10`, undashed lowercase UUIDv4, `/report.md`, integer byte count 1–16384 and the report digest. |
| `pin.json` | Trusted operator supplies `source_deployment_id`, `restored_deployment_id`, `project`, `repo`, `principal` and `manifest_sha256`. Pin the exact source file's SHA-256 from independent custody, including any final newline. Verify the operator's original project and repo against the case binding. Obtain the destination ID independently from the new release. |
| `reader.json` | Destination operator supplies `deployment_id`, `project`, `principal` and `session_token` for the fresh robot. Its remaining lifetime must be under 24 hours. |

Use 32 alphanumeric characters for deployment IDs and 64 lowercase hexadecimal characters for SHA-256 digests. The verifier binds the inventory digest but does not inspect the backup inventory itself. Verify its contents separately. Never construct the trust pin from an untrusted restore.

Use an independently verified runtime containing the 2.12.2 executable at `bin/pachctl`. On this isolated host only, check that local port 30650 is free. Run a dedicated forward in one terminal using reviewed destination variables.

```sh
kubectl --kubeconfig "$RESTORE_KUBECONFIG" --context "$RESTORE_CONTEXT" \
  --namespace "$RESTORE_NAMESPACE" port-forward --address=127.0.0.1 svc/pachd 30650:30650
```

In a second terminal from the Agent Manager root run

```sh
cd harness
python3 -B -S -W error -m pach_harness.restore_verify \
  --runtime "$RESTORE_RUNTIME" --pin "$PRIVATE/pin.json" \
  --manifest "$PRIVATE/source.json" --robot "$PRIVATE/reader.json"
```

Exit zero requires `verified_read_only`, a matching manifest digest and `decision=HOLD`. The reader checks version, anonymous rejection, deployment and expiring principal before each read. It verifies commit identity, completion, the single-file listing and exact bytes. The connection uses plaintext loopback. Deployment IDs cannot authenticate a server or prove physical independence. Exit one means the sample is unverified. Preserve the failed copy and resolve mismatches before a fresh isolated attempt. Never substitute a branch head, publish a replacement commit or rerun a job to repair evidence.

## Close the drill

Revoke the temporary reader and verify it has lost access. Stop the forward and isolate the copy. Record the backup inventory, custody checks, deployment pins, readback status, recovery time and any gaps. Compare later events to independent records. A consumed grant stays consumed, revoked access stays revoked and uncertain outcomes remain held. Do not promote the copy or reconnect external effects. A single match cannot establish freshness, complete cluster recovery or write safety.

For offline regression only, run `python3 -B -S -W error -m unittest discover -s tests -p test_restore_verify.py` from `harness`.
