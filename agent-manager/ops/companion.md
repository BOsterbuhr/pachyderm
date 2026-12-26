# Local run control

The companion CLI submits, inspects, suspends and exports a synthetic run over one authenticated loopback endpoint. Each request names an endpoint, tenant and project. The CLI leaves pachctl, its active context and cluster credentials untouched. This exercise manages local run state. It launches no workers and makes no deployment requests.

## Set up the trusted listener

Run from `harness` with Python 3.11 or later. Use a dedicated local test CA. Provision the server, each manager and each observer with a separate private directory containing `ca.crt`, `tls.crt` and `tls.key`. Give each party its own leaf certificate and key. Keep the CA signing key elsewhere. The server certificate needs server authentication and an IP subject alternative name for 127.0.0.1. Client certificates need client authentication and one URI subject alternative name of the form `spiffe://pam.local/TENANT/PROJECT/ROLE`.

Configure an operator-owned JSON policy with schema 1 and a principals array. Each record contains exactly `sha256`, `role`, `tenant` and `project`. Set sha256 to the lowercase digest of that client's DER leaf certificate. Keep the policy, TLS material and database out of the repository. Use absolute paths. The database's parent must be a private directory owned by the server user with mode 0700.

For example, set the variables below to the prepared locations. This creates a policy for one manager with URI `spiffe://pam.local/pilot/review/manager`. Use a fresh policy path.

```sh
umask 077
: "${SERVER_TLS:?}" "${MANAGER_TLS:?}" "${PRIVATE:?}"
ENDPOINT=https://127.0.0.1:18444
python3 -B -S - "$MANAGER_TLS/tls.crt" "$PRIVATE/identities.json" <<'PY'
import hashlib, json, pathlib, ssl, sys
leaf = ssl.PEM_cert_to_DER_cert(pathlib.Path(sys.argv[1]).read_text())
grant = dict(sha256=hashlib.sha256(leaf).hexdigest(), role="manager", tenant="pilot", project="review")
with open(sys.argv[2], "x") as out:
    json.dump(dict(schema=1, principals=[grant]), out)
PY
python3 -B -S -m pach_harness.companion_server --endpoint "$ENDPOINT" \
  --tls-dir "$SERVER_TLS" --identity-policy "$PRIVATE/identities.json" \
  --database "$PRIVATE/control.db"
```

The server requires a verified client certificate and checks its pin, URI, role and scope on every request. A manager can invoke all four commands. An observer can inspect and export. Workers and unknown identities have no access. Remove a grant by atomically replacing the policy. An unreadable or malformed policy denies access. Prior offline copies remain readable.

## Submit and inspect

Use a second terminal in `harness` with the same endpoint and client directory. Use public synthetic text only. The goal can appear in shell history and in the local database. A revision is a lowercase SHA-256 pin. The example hashes a local synthetic revision label.

```sh
ENDPOINT=https://127.0.0.1:18444
: "${MANAGER_TLS:?}" "${PRIVATE:?}"
pam_control() {
  python3 -B -S -m pach_harness.companion --endpoint "$ENDPOINT" \
    --tls-dir "$MANAGER_TLS" --tenant pilot --project review "$@"
}
REVISION=$(python3 -B -S -c 'import hashlib; print(hashlib.sha256(b"synthetic-review-v1").hexdigest())')
pam_control submit --key review-1 --goal "Review synthetic quota" --revision "$REVISION" --budget 5
```

Repeat the same submission to retrieve the existing run. Changing an input under a previously bound key produces a conflict. Keys may contain up to 64 letters, digits, dots, underscores or hyphens and must start with a letter or digit. The goal limit is 500 printable UTF-8 bytes. The budget is 1 through 100. Use the returned run ID below.

```sh
: "${RUN_ID:?Set RUN_ID from the submission result}"
pam_control inspect "$RUN_ID"
pam_control export "$RUN_ID" --output "$PRIVATE/review.json"
pam_control suspend "$RUN_ID"
pam_control inspect "$RUN_ID"
```

Active, held and suspended runs return HTTP 202 and `"status":"pending"`. The CLI exits successfully without creating a file or polling. A suspended run stays suspended. The companion has no completion route. A trusted controller can publish a verified receipt, or the [step service](controlled-steps.md) can complete a bound simulation when all its actors finish successfully. For a completed run, export returns HTTP 200 and writes a new private file without replacing anything. The file contains scope, run ID, revision, state, budget and remaining count. It excludes goals, credentials, attempts and receipt bodies.

Run control uses `/control/v1/`. The redacted export always reports unsigned integrity and unknown target effect. The [Manager v1 signed export](envelopes.md) is separate. For independent archive checks, use [offline review](archive.md).

Failures exit 2 and interruptions exit 130. There are no automatic retries. After an uncertain submission, use the identical inputs and original key to recover the run. Inspect before repeating a suspension. Stop the server with Ctrl-C. The local database persists.

## Verify offline

```sh
python3 -B -S -W error -m unittest tests.test_companion tests.test_run_control
```

The loopback tests use disposable certificates generated with OpenSSL and a temporary database. They require no active Pachyderm installation.

The process-level check runs the client and server in separate Python processes using disposable certificates. It restarts the listener twice against one database. The same admission key returns the original run. Suspension persists, the observer cannot suspend, pending export creates no file, and the trusted local controller can complete a separate run with a synthetic receipt. After the second restart, the observer can export the summary until its pin is removed. The next read must fail while the manager still has access.

```sh
python3 -B -S -W error -m unittest discover -s tests -p test_companion_restart.py
```
