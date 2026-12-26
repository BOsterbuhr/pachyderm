# Review a signed agent tree offline

Use this exercise only with approved synthetic cases. The archive records the public tree at export time. A reviewer can check which agent delegated work, the reasons agents gave, the files and job receipts they recorded, and any detectable gaps. A valid signature attributes these bytes to the holder of the signing key. It cannot establish who produced the original snapshot, whether a service told the truth, or whether an external deployment changed.

## Run the disposable exercise

From `agent-manager/harness`, use Python 3.11 or later and a trusted local `openssl` executable. The test creates temporary P-256 keys, runs the simulation, copies the package and deletes the original database, signer and snapshot. It then reconstructs the case and Console from the package and public key alone. A skip means the signing tool is unavailable.

```sh
python3 -B -W error -m unittest discover -s tests -p test_archive.py -v
```

For manual review, run the commands below from the same directory. Set `CASE` to a private working directory, `SIGNER` to a dedicated disposable signing PEM and `TRUST` to its public PEM obtained from the signer through an independent channel. Keep both keys outside the bundle. The signer needs an unencrypted file, so keep the key on an isolated signing host with restrictive file permissions. Use separate accounts or machines for capture, signing and review. The local exercise cannot enforce custody separation.

1. Capture a synthetic tree. A pilot operator can supply the matching public `snapshot.json` instead. Never send a database, journal, runtime home, credential or raw tool transcript to the signer.

   ```sh
   python3 -B -m pach_harness --db "$CASE/source.db" tree --snapshot "$CASE/run.json"
   ```

2. On the signing host, inspect the public text, reports and task packet. Export only after confirming the data can be shared. The command creates a new directory. Use a new version for each export.

   ```sh
   python3 -B -m pach_harness.archive export "$CASE/run.json" "$CASE/v1" --signing-key "$SIGNER"
   ```

3. Copy the entire `v1` directory to a separate review host. Use a trusted installation of the harness with external connectivity disabled. Supply the public key independently. Compare the reported run ID with the expected case. Open the generated HTML only after checking the CLI report.

   ```sh
   python3 -B -m pach_harness.archive verify "$CASE/v1" --trusted-key "$TRUST" --console "$CASE/review.html"
   ```

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | Signed on export or verified on review. No gaps detected within the tree schema. | Review the recorded findings. Target effect remains unknown. |
| 1 | Signature operation succeeded, with missing or unresolved evidence. | Inspect `gaps` and the warning in the generated page. Preserve the incomplete version. |
| 2 | Verification, validation or file operation failed. | Reject the copy for review. Recheck the external key, inventory, version and destination paths. |

The optional HTML is a derived view outside the bundle. Never accept supplied HTML as evidence. Regenerate it from verified bytes into a fresh path. The CLI never calls a model, cluster, sandbox, target or session database. The Python interfaces are `export_archive(snapshot, directory, signing_key=...)` and `verify_archive(directory, trusted_key=...)`. Both return the public snapshot alongside the report. The CLI omits its contents from stdout.

## Coverage and limits

The exact inventory consists of `snapshot.json`, `manifest.json` and `manifest.sig`. The signature covers the v1 manifest using OpenSSL `dgst -sha256`. The manifest binds the canonical UTF-8 snapshot by length and SHA-256. The verifier checks the signed bytes, rebuilds the expected manifest and validates the snapshot again before rendering. It rejects extra files, linked files, conflicting ownership, invalid chronology and digest mismatches.

The file reader accepts at most 1 MiB of snapshot JSON, 4 KiB of manifest and 1 KiB of signature. The public tree allows up to 10 agents across three levels below the root and 210 rows per remaining table. UTF-8 artifact bodies are limited to 16 KiB each and 64 KiB combined. The six-agent simulation uses about 7.4 KB per export with a disposable P-256 key. Measure each version separately before sizing retention.

- The public field list omits raw tool arguments, endpoints, private state and provider settings. Credential detection only catches common patterns. Tasks, stated reasons, filenames, results, images and artifact contents remain readable plaintext. Inspect them before signing.
- For a simulation, the verifier recomputes the review counts and source digest. For a pilot, it checks the recorded project, owner, source commit and file digest against the task packet, job, output and datum counts. The recorded image and spec commit allow comparison with a separately approved revision.
- A live pilot also has a sandbox receipt for each decision. Missing receipts, unsuccessful jobs, sequence gaps, unfinished agents and unconfirmed cleanup remain visible. Recorded cleanup is a producer assertion. No control plane is queried.
- This format excludes the independent destination log, approval history, session database and call journal. A consistently omitted event before signing may be undetectable. A reviewer cannot infer grants, call retries, deployment effects or readiness. Simulation and new execution require separate authorization.

## Custody and recovery

An independent custodian should retain every signed version, trusted key history and expected run ID together with the version's access and transfer log. Restrict access to the assigned tenant and reviewer. Record retention dates, suspend expiry for holds, release a hold only under the agreed process and record authorized expiry. Reverify a retained copy before retiring the source. This prototype provides no managed retention lock, hold service, key rotation, authorization or access log. Leave the live PFS chunk store under normal garbage collection.

Offline review exercises evidence recovery only. The separate B02 disaster recovery gate remains open. It needs a matching database and chunk-store backup, a recorded recovery point, a write-fenced disposable restore, a read of the same project, repository, commit and path, and comparison of its bytes to the recorded digest. Reconcile later attempts and consumed grants before allowing writes. An export cannot restore PFS or authorize a retry.
