# Verify one Dex login at both policy boundaries

This operator-only B07 check covers the two [host review cases](native-auth.md#inspect-the-completed-host-cases) on the dedicated local pilot. It checks a live ID token twice. The manager validates the signed identity and pachd exchanges the same token for a short native session. The [result](../evidence/issuer-probe.json) excludes user IDs, credentials, identity claims and certificate material.

## Run on the prepared workstation

Start the [two trusted forwards](native-auth.md#start-the-existing-installation) and check the Docker Desktop release. Use only the owner-controlled runtime and prepared Python environment with the [pinned JWT libraries](../harness/requirements-identity.txt). The example uses the existing private Python 3.14 dependencies.

```sh
umask 077
export RUNTIME="$PWD/.runtime"
cd harness
PYTHONPATH="$RUNTIME/python/3.14" python3.14 -B -S -W error -m pach_harness.issuer_probe --runtime "$RUNTIME" check
```

The prepared installation already has a private subject registry. On a fresh instance with the two approved cases and profile mappings, perform the same command once with `enroll` in place of `check`. Enrollment requires both live logins and explicit native project policies. It pins the two distinct signed subjects in `native/oidc/subjects.json` using exclusive creation. A later subject change, missing file or nonempty revocation list blocks the paired check. Never replace a pin to clear a failed result without reviewing the underlying identity change.

For the recorded expiry test, use `expiry` in place of `check`. Allow about five minutes. Both short native sessions must first work. At two seconds past each signed expiry, the probe requests WhoAmI again and requires the specific invalid-or-expired credential response within ten seconds of expiry. Pachyderm reports an expired token until its cleanup removes the row. After cleanup the client sees an invalid token. The probe accepts these two exact errors only for expiry. A natural timeout cannot prove early revocation. An outage or missed window fails the test. The check measures denial after expiration and leaves the long-lived workstation profiles in place. See also the [disposable Dex key rotation](dex-rotation.md).

## What is checked

1. Verify the cluster ID, deployment ID and anonymous rejection. Load only the local Dex leaf certificate. Check the issuer, endpoint paths, signing algorithm and client authentication method. Discovery never selects a network destination.
2. Use the prepared operator credentials for a new authorization-code flow for each account. Check state before code exchange. Check the nonce, signature, issuer, exact audience, verified email and five-minute maximum lifetime. Resolve the key by its unique ID against the pinned provider's current key set.
3. Send the ID token through stdin to the bundled `pachctl auth login --id-token` in a new private temporary configuration. Verify the exact WhoAmI and projectViewer grants. The CLI rounds the displayed expiry down to the minute, so the quick check accepts a display at most 60 seconds before the signed expiry. It cannot establish a second-level lifetime. The saved workstation sessions stay unchanged.
4. Require the signed subject, native user, project, tenant and observer role to agree before reading the actual eight-turn checkpoint. Exercise mismatched issuer, audience, project, principal, role and tenant on the manager. Revoke a private copy of the mapping and require denial of the next poll, even with a current cursor. Confirm the native session remains valid for the positive control.

This is a dedicated operator exercise. The [viewer service](view-service.md) authenticates its own peers with mTLS and checks their mapped native sessions. It does not receive the client secret or use the probe's enrollment file as a live identity store. The experiment leaves direct Pachyderm metadata visibility, production issuer enrollment and production trust distribution open.
