# Agent Review in the Pachyderm Console fork

The development fork includes a project navigation entry and a read-only route. It is disabled by default. One local installation selects one approved pilot project. The browser's live Pachyderm session must match a user in the project review policy. A second check requires a trusted backend certificate. Neither authentication method alone can open the review.

## Running installation

Open [Console](http://localhost:4000) or [the six-agent review](http://localhost:4000/project/pam-tree-59958b9891/agent-review). Use the local reviewer identity in the private runtime. The [fork runbook](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot) covers the ARM64 builds, sign-in, port forwarding, certificate renewal and rollback. Dex received a dedicated client. The original provider Secret and existing PVC remain in place. No API or native permission changes were required.

The deployed review uses a closed copy of the synthetic checkpoint with live grant checks. Chromium followed the Dex redirect and returned to the review. It showed six agents and 26 events. Selection and search worked. Anonymous and peer requests returned 403. Revoking only the fresh browser token removed the protected content and returned the browser to sign-in. A separate request verified three jobs and six file references without file bodies. A rolling update renewed the proxy identity and replaced the pod successfully. The one local mTLS chain lasts 30 days. The relay uses neither a Kubernetes token nor a saved user session.

The [installed API test](../evidence/console-role.json) removed only the synthetic reviewer's projectViewer grant on the six-agent example. The same authenticated session was denied with HTTP 403 and an empty body while WhoAmI still succeeded. After restoring the exact original grant, the response matched byte for byte. The peer stayed denied. This checks the API directly. The separate Chromium test above covered session revocation. Other tenants, resumable incremental delivery and browser behavior during a project grant change still need qualification.

## Check the installed project role

Confirm the [prepared workstation](native-auth.md), private deployment pin, session files and the local Console forward to the trusted proxy. Never forward another process on port 4000. Run from the standalone root.

```sh
export RUNTIME="$PWD/.runtime"
cd harness
python3 -B -S -W error -m pach_harness.console_role_probe --runtime "$RUNTIME" check
```

The default check here is read-only. It also compares the effective project permissions of both subjects with their expected scopes using `auth check project`. The newer schema 2 probe requires two separate empty 403 responses during withdrawal. It checks for zero effective roles and permissions before and after those responses, then verifies effective access after restoration. The linked schema 1 sample predates these extra checks. The relay returns a generic denial for other failures too, so a 403 by itself cannot establish the cause.

For the restricted fork add `--require-hidden-metadata` to the check. This verifies [denied peer lookups and filtered catalogs](observer-access.md) plus empty effective project and repository permissions before and after the review. There is no fallback to visible metadata. The default records `foreign_inspection_denied=false` for the installed release.

The operator must have exclusive control of the sample grants during a change. The native update has no compare-and-swap guard. During an exclusive pilot test, use `withdraw-and-restore` in place of `check` to temporarily interrupt reviewer access to this example. The helper requires the exact baseline of a root owner and the one reviewer. It attempts restoration in a finally block, even after a timeout. A process kill or server outage can prevent restoration. If interrupted, use the dedicated operator context to inspect the original project and restore only the missing projectViewer grant for the prepared reviewer if the owner is unchanged. Investigate any unexpected binding before acting. Run the read-only check again. No credentials or access tokens should enter the report.

## Configure the loopback test

Run the backend and the Python relay in the same trusted network namespace. Use only the prepared Docker Desktop pilot with the private runtime, trusted pachd forward and existing project policy. Use a dedicated certificate authority. Configure the relay with a loopback server certificate for 127.0.0.1 and the proxy with a client certificate whose only URI is `spiffe://pam.local/synthetic/PROJECT/observer`. Replace PROJECT with the approved project name. Each TLS directory contains `ca.crt`, `tls.crt` and `tls.key`. Keep the CA signing key offline, and keep private keys, credentials, cookies and session files out of browser configuration and logs.

Use the [dispatch identity policy](recovery.md) format with exactly one entry. Pin the DER SHA-256 of the proxy certificate, role `observer`, tenant `synthetic` and the configured project. Keep the file operator-owned at mode 0600. The project review policy under the native runtime is separate. It authorizes the current native user and is rechecked on every request.

```sh
(cd harness && python3 -B -S -m pach_harness.view_service --console-proxy \
  --runtime "$RUNTIME" --tls-dir "$RELAY_TLS" --identity-policy "$PROXY_POLICY" \
  --reviewer-cert "$PAM_REVIEW_TLS_DIR/tls.crt" --port 18448)
```

For a two-agent host case, add `--host-step`. Supply absolute paths. In the fork's Console backend configure the following values.

| Variable | Value |
| --- | --- |
| REACT_APP_RUNTIME_AGENT_REVIEW | true |
| PAM_REVIEW_PROJECT | The authorized pam-tree project, such as pam-tree-59958b9891 |
| PAM_REVIEW_PORT | 18448 |
| PAM_REVIEW_TLS_DIR | Absolute directory for the proxy client certificate and key |

Only the feature flag belongs in the frontend. Keep session headers out of access logs. Route the exact GET path `/agent-manager/v1/reviews/PROJECT` to the Console backend on the same origin as the page. The upstream route is always `/snapshot`. It has no profile selector or query string. The relay reads the authorized project checkpoint and removes file bodies, VM identifiers, raw commands and job images. The response records an unknown target effect. File and job links still require native permission.

## Resume a review in the development build

The reviewer selects an agent to see its latest recorded action reason, with earlier reasons available by event number. A delegation belongs to the parent row. Public action details describe the recorded event. They do not establish authorship, private reasoning or the effect of an external action.

The browser sends the last accepted `X-Pach-Review-Cursor` on the next GET. The handler reads and authorizes the full snapshot every time. The cursor binds the project, run and ordered event prefix to a version. It carries no authority. The response includes a new cursor, a decimal `X-Pach-Review-After` offset, the full metadata and only events beyond that offset. An unchanged history returns zero events. A stale prefix resets to offset zero. A malformed cursor is rejected. Access denial returns no review or cursor. An older server can still send a complete response without either header.

The poller keeps the page and cursor in memory. Missing access, timeout, hide or a failed merge clears the page. A version check for the same run and session survives a retry, preventing a second older reply from reappearing. The check resets across accounts, projects and unmount. Repeated Refresh clicks share the pending request's deadline. The poll interval and request deadline are each 15 seconds, so revocation does not imply instant removal.

### Repeat the component check

Use a trusted fork checkout with both Console package lockfiles installed, Node and `playwright-core` 1.56.1 on the host module path. Preload `mcr.microsoft.com/playwright:v1.56.1-noble` in the local Docker Desktop Linux context. Use the prepared two-account runtime from the standalone root. Specify the installed dependencies directory containing playwright-core in `NODE_PATH` if necessary.

```sh
python3 -B -S -W error core/tests/console-proxy.py \
  --runtime "$RUNTIME" --backend "$TRUSTED_CONSOLE_BACKEND" \
  --require-resume --browser-frontend "$TRUSTED_CONSOLE_FRONTEND"
```

Omit the browser option for the handler checks alone. [Recorded results](../evidence/console-resume.json) use the closed six-agent example. The browser sees a constructed 12-event prefix with final metadata. Subsequent requests are intercepted and passed over a pipe to the test driver. The driver uses an existing native session with the temporary handler and mTLS relay. It returns only validated public data and status to Chromium. The container has no network, pilot credentials or certificate material. It mounts the project component bundle, test driver and Playwright library read-only.

The component test checks the next 14 events, empty replay, exact search results before and after the update, selection, six action reasons, and the job and file links for each agent. It checks that the page clears when the temporary proxy policy denies access. It does not open those links, remove a native role or deploy Console. The remaining deployment test must observe events appended during a run, switch accounts and projects, and verify clearing and fresh authorization across withdrawal and restoration of the native project role.

## Check the handler without resuming and disable the feature

From the manager root, run the following with the two prepared test accounts, trusted fork backend and its installed dependencies. Use the operator-owned absolute paths. This launches a temporary loopback handler and relay. It reads existing native sessions, never passes admin credentials to the handler, and revokes only the newly created proxy's local policy entry.

```sh
python3 -B -S core/tests/console-proxy.py --runtime "$RUNTIME" --backend "$TRUSTED_CONSOLE_BACKEND"
```

The native six-agent fixture returned 26 events, three jobs and six file references. Missing and wrong-user sessions were denied. Revoking the proxy certificate denied the next read. This check covers the handler and native relay. The deployed browser check above is separate from this handler test. To disable the feature, remove the flag on the backend and frontend, stop the local relay, revoke the proxy and restart Console. This does not retract earlier exports.
