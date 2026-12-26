# Local Pachyderm transport

The standalone example below predates native authentication. For the prepared cluster use [native authentication](native-auth.md) and the [integrated workflow](integration.md). Keep authentication enabled.

The Python host owns all CLI access. Give a model or sandbox only typed tool calls and opaque handles. Never mount the CLI, pilot configuration, PFS, S3 credentials or a Kubernetes context in an agent. This pilot accepts synthetic data on a dedicated disposable cluster. The local chart disables authentication. Anyone who can reach pachd can bypass the host's authorization checks.

## Check the endpoint

Use the 2.12.2 CLI and server, the resources in [pilot-values.yaml](pilot-values.yaml) and a port forward bound to `127.0.0.1` for the dedicated pachd service. Verify the context, namespace, node and endpoint independently before using them. Version negotiation checks compatibility only. It cannot authenticate a deployment or distinguish two clusters running the same version.

Run from `agent-manager/harness` with Python 3.11+. Set `PAM_ENDPOINT` to the explicit forwarded address such as `grpc://127.0.0.1:30650`. Set `PAM_PACHCTL` to the absolute path of the verified release executable. Use the approved BusyBox image available to the worker, preferably `busybox@sha256:<64 lowercase hex characters>`, in `PAM_IMAGE`. A numeric BusyBox tag is supported for local testing and may resolve to different bytes later.

```python
import os
import secrets
from pach_harness.live_pach import LivePach

pach = LivePach(os.environ["PAM_ENDPOINT"], project="pam-" + secrets.token_hex(6),
                image=os.environ["PAM_IMAGE"], pachctl=os.environ["PAM_PACHCTL"],
                node="desktop-worker")
print(pach.probe())
```

Only the version check contacts pachd in this example. Each command runs without a shell, with a fresh temporary home and an explicit metrics-disabled Pachyderm config. The CLI inherits no active context, transaction, token or proxy. Commands time out individually after 180 seconds by default. The adapter suppresses raw server error text and avoids logging the packet.

## Exercise one revision

The following continuation creates resources on the selected pilot and retains them for inspection. It never updates or deletes existing projects or pipelines. Choose a new project for each revision and let the earlier jobs finish in their original project.

```python
pach.provision()
evidence = pach.put_evidence("a2", b"Synthetic review. Check quota.")
assert pach.get_evidence("a2", evidence["commit"]) == b"Synthetic review. Check quota."
first = pach.publish({"dispatch": "sample-A", "source": evidence})
second = pach.run({"dispatch": "sample-B", "source": evidence})
assert second["output"]["dispatch"] == "sample-B"
assert pach.wait(first)["output"]["dispatch"] == "sample-A"
assert first != second["commit"]
```

1. Provision creates a fresh project and an empty `tasks` repo. It compares the merged dry run with the exact requested spec, creates `review-notes`, and records pipeline version 1 and its spec commit. It rechecks the revision before each publication. The worker and sidecar each request 50m CPU, 128 MiB RAM and 128 MiB of storage.
2. The host resolves an authenticated caller and artifact handle before invoking evidence methods. The owner must be `a1` through `a10`. Each owner gets its own `evidence-aN` repo and a fixed `/report.md` path. A parent reading an authorized child's result passes the original child's ID. A sibling's request must fail at the host. The transport checks the exact owner and commit binding again. Evidence writes cannot trigger the transform.
3. Publish replaces the single `/task.json` on `tasks@master` using an explicit commit ID and canonical compact UTF-8 JSON with sorted keys. The adapter binds the commit to the expected length and SHA-256 before finish. Each finished commit is read back at its ID. The input glob matches only that file. `every_job` processing prevents a content cache hit from satisfying the receipt check.
4. The BusyBox transform copies the task to `/pfs/out/task.json`. This checks transport and lineage. A handle in the task is a recorded reference, so this transform neither opens the evidence repo nor performs semantic review. The trusted host must fetch the authorized bytes and verify their hash before constructing a task that needs their contents.
5. Wait verifies the exact project, pipeline, job, version, successful single datum, finished output and direct provenance from both the input commit and pinned spec commit. It requires a single output file with the expected path, size and SHA-256. A job ID alone is ambiguous across pipelines in a commit set. Preserve the entire verified receipt.

Reports must be nonempty printable UTF-8 text with ordinary whitespace, up to 16 KiB each and 64 KiB cumulatively per adapter instance. Packets may contain up to 32 KiB. Obvious credentials are refused. The guard cannot detect arbitrary secrets. Validate and redact before submitting any content. The harness must protect receipts because they include the decoded task.

## Handle failures

- A lost start reply can be reconciled only with a matching unique marker on the open input head. An ambiguous upload must match the exact bytes at the pinned commit before finish. A lost finish reply requires a finishing or finished commit and a verified read. The adapter never automatically repeats a write.
- An unresolved write blocks publication to that repo in the current process. Preserve the project and commit for investigation. Inspect the exact commit, job and worker events using an isolated operator context. Do not blindly finish a partial commit, create a replacement dispatch, or substitute a branch head. A failed wait can be retried using the original, verified input ID in the same process.
- The bindings, byte budget and lock are process-local. Use one host writer. Restart recovery, durable dispatch uniqueness, a transactional delivery gate, authenticated per-principal PFS and S3 authorization, retention and deletion controls remain production work. These hashes detect changes to expected bytes. They do not make the storage tamper-proof.

## Offline verification

```sh
python3 -B -W error -m unittest discover -s tests -p 'test_live_pach.py'
```

The test suite simulates CLI responses including concatenated raw JSON, mismatched job counters, lost replies, extra files and altered provenance. Its success does not establish that a cluster is running.
