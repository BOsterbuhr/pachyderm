# Open a certificate-bound local review

Use the [prepared native pilot](native-auth.md) and the trusted workstation only. Verify the Docker Desktop context, release and loopback gRPC forward. The operator owns the private runtime, both synthetic sessions and the per-project observer policies. The service uses the existing native identity and grant checks. It never needs a root session, issues a native grant or exports a file. The listener is separate from the deployed Pachyderm Console.

## Prepare disposable identities

From the repository root, set `RUNTIME` to the absolute private pilot directory and run the following in a trusted shell. The example binds one certificate to the reviewer on the published HOLD project and one to the peer on PASS. It also creates an unlisted certificate for a denial test. Each client has exactly one scope. Do not reuse this CA or its keys for other services.

```sh
umask 077
cd harness
export D="$(mktemp -d)"
python3 -B -S - <<'PY'
import json, os
from pathlib import Path
from pach_harness.dispatch_demo import certificates

directory = Path(os.environ["D"])
hold, passed = "pam-tree-2464ba8829", "pam-tree-0fe9198965"
clients = {name: ("synthetic", project, "observer") for name, project in
           (("reviewer", hold), ("peer", passed), ("unlisted", hold))}
pins = certificates(directory, hold, principals=clients)
entries = [dict(sha256=pins[name], tenant=tenant, project=project, role=role)
           for name, (tenant, project, role) in clients.items() if name != "unlisted"]
(directory / "identity.json").write_text(json.dumps(dict(schema=1, principals=entries)))
PY
```

Keep the directory at mode 700 and the policy at 600. The service uses `$D/service` for its TLS endpoint. It pins the SHA-256 of each named client certificate’s DER bytes to the corresponding host profile. Every approved client needs the single URI `spiffe://pam.local/synthetic/PROJECT/observer` matching its policy entry. The certificates expire after one day. Never pass the operator profiles or the CA signing key to a browser.

## Run the service

```sh
python3 -B -S -m pach_harness.view_service --runtime "$RUNTIME" \
  --tls-dir "$D/service" --identity-policy "$D/identity.json" \
  --reviewer-cert "$D/reviewer/tls.crt" --peer-cert "$D/peer/tls.crt" \
  --host-step --port 18448
```

For a single reviewer, omit both the peer policy entry and `--peer-cert`. For the earlier six-agent project, issue a fresh matching reviewer certificate and use its approved tree policy without `--host-step`. Use the peer certificate with the HOLD project only when testing the native foreign-user denial. Generate its URI and policy entry for HOLD together.

A dedicated local browser profile with the disposable CA and the assigned client certificate and key can open [the local Console](https://127.0.0.1:18448/). Use a modern browser with JavaScript and timed fetch support. The page checks access every 15 seconds while visible and again when returning to a hidden tab. A failed check clears the review. A changed run or version triggers a reload. A viewer who already received the data could still retain a copy.

From a second trusted shell with the same private `D`, test without importing keys into a browser.

```sh
read_review() {
  curl --silent --show-error --noproxy '*' --cacert "$D/$1/ca.crt" \
    --cert "$D/$1/tls.crt" --key "$D/$1/tls.key" "https://127.0.0.1:18448$2"
}
read_review reviewer '/events?after=4'
read_review peer '/events?after=8'
read_review unlisted '/events'
```

Expect four events, an empty page at the current version and a generic 403 denial respectively. The endpoint returns at most 32 events and 1 MiB. Start at `/events` and use `next` as the next `after` until it equals `version`. Responses contain event metadata and public text. File bodies, credentials, policy records and runtime diagnostics stay on the workstation. All responses disable caching. Only GET is supported.

Every request reloads the certificate policy and the local native session. Native grant, profile, policy and checkpoint failures each deny the request, including an unchanged cursor. To revoke a certificate, atomically replace the private policy without its entry. Recheck the same cursor and expect 403. Restart with a fresh approved mapping to change a profile or project. Stop with Ctrl-C, remove temporary browser credentials and securely dispose of the private test directory.

## Search this review

Type a term in **Search events** above the decision log. The filter combines with the selected agent and the decisions checkbox. Clear it to see the full log again. Typing filters the current authorized page locally, keeping the query out of navigation history. Polling continues during searches.

For an authenticated API search, add a literal `q` term of up to 80 printable characters, URL-encoded as UTF-8. For example, `read_review reviewer '/events?after=4&q=capacity'` matches event 5 on the HOLD fixture. Use public terms only. The service searches the current review’s agent names and IDs, tool names, event kinds, summaries and public explanations case-insensitively. It excludes file bodies, private state and other projects. Each API search rechecks live access.

Keep the same term across pages. The cursor advances over all scanned events even if the page contains zero matches. Stop when `next` equals `version`. Reset `after` to zero when changing the query.

## Repeat the two-project service check

From `harness` on the prepared workstation, run the command below. It creates two temporary listeners in sequence, each on an unused IPv4 loopback port. Fresh certificates and authorization files are removed when each listener stops. It reads both actual native host projects without changing their grants.

```sh
python3 -B -S -W error -m pach_harness.view_probe --runtime "$RUNTIME"
```

The [recorded result](../evidence/view-service.json) covers both HTML responses, cursor four, case-insensitive event search, no-store headers and refusal of mutation, unlisted certificates and request-supplied scopes. Removing one certificate blocks the next poll and search while the second reader still has access. The second listener assigns both certificates to HOLD. Even though both certificates pass the transport check, the native peer profile is denied the page and cursor. This check uses the local HTTP service. It does not establish what someone with a raw Pachyderm token could discover about other projects.

## Repeat the browser check without any credentials

Run from the repository root with Node, playwright-core 1.56.1 and its matching Chromium headless shell installed in a disposable test environment. Keep the browser separate from operator profiles and the pilot. The [fixture generator](../core/tests/view_pages.py) uses only the two published host examples and a synthetic failed and cancelled pair. The [browser test](../core/tests/view-browser.cjs) intercepts all page requests.

```sh
python3 -B -S -W error core/tests/view_pages.py | node core/tests/view-browser.cjs
```

The isolated Linux ARM64 run used Chromium 141.0.7390.37 inside the Microsoft Playwright 1.56.1 image with networking disabled. Both widths, 390 and 1360 pixels, passed. Checks cover event counts, search hits, filter reset and focus, the Capacity child’s parent and task context, switching between events, files and jobs, and separate failed and cancelled states. A simulated tab switch leaves a request outstanding, then denies the second poll. A delayed success for the first request cannot reveal the review again. Only the separate live service check exercises real access control.
