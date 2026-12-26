# Agent Review in the Pachyderm Console fork

The development fork includes a project navigation entry and a read-only route. It is disabled by default. One local installation selects one approved pilot project. The browser's live Pachyderm session must match a user in the project review policy. A second check requires a trusted backend certificate. Neither authentication method alone can open the review.

## Running installation

Open [Console](http://localhost:4000) or [the six-agent review](http://localhost:4000/project/pam-tree-59958b9891/agent-review). Use the local reviewer identity in the private runtime. The [fork runbook](https://github.com/BOsterbuhr/pachyderm/tree/development/console/local-pilot) covers the ARM64 builds, sign-in, port forwarding, certificate renewal and rollback. Dex received a dedicated client. The original provider Secret and existing PVC remain in place. No API or native permission changes were required.

The deployed review uses a closed copy of the synthetic checkpoint with live grant checks. Chromium followed the Dex redirect and returned to the review. It showed six agents and 26 events. Selection and search worked. Anonymous and peer requests returned 403. Revoking only the fresh browser token removed the protected content and returned the browser to sign-in. A separate request verified three jobs and six file references without file bodies. A rolling update renewed the proxy identity and replaced the pod successfully. The one local mTLS chain lasts 30 days. The relay uses neither a Kubernetes token nor a saved user session.

The pilot has a single project and returns full snapshots on polling. Other tenants, resumable incremental delivery and browser behavior during a native project grant change still need qualification.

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

## Verify and disable

From the manager root, run the following with the two prepared test accounts, trusted fork backend and its installed dependencies. Use the operator-owned absolute paths. This launches a temporary loopback handler and relay. It reads existing native sessions, never passes admin credentials to the handler, and revokes only the newly created proxy's local policy entry.

```sh
python3 -B -S core/tests/console-proxy.py --runtime "$RUNTIME" --backend "$TRUSTED_CONSOLE_BACKEND"
```

The native six-agent fixture returned 26 events, three jobs and six file references. Missing and wrong-user sessions were denied. Revoking the proxy certificate denied the next read. This check covers the handler and native relay. The deployed browser check above is separate from this handler test. To disable the feature, remove the flag on the backend and frontend, stop the local relay, revoke the proxy and restart Console. This does not retract earlier exports.
