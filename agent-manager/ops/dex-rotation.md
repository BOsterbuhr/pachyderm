# Rehearse Dex signing-key rotation in isolation

The [operator runner](../core/tests/dex_rotation.py) creates a fresh Dex issuer and a Python verifier on Docker Desktop for macOS. This checks the local OpenID Connect login and signature-verification path with synthetic identities. It does not rotate the installed pilot issuer, replace a TLS certificate, contact Pachyderm or qualify production key management.

## Operator result

The [isolated run](../evidence/dex-rotation.json) returned `verified` for RS256 with a 12-second signing interval and 30-second tokens. The subject remained stable across rotation. The new key verified a fresh token, the old key failed on that token, and the first key disappeared from the issuer's published keys. The verifier rejected both the retired key lookup and the expired first token. This observation covers one temporary issuer and verifier.

## Prepare

Run from the Agent Manager repository root with Python 3.11 or newer, Docker, OpenSSL and htpasswd. The runner uses only the local Docker Desktop socket at `$HOME/.docker/run/docker.sock`. Use an operator account with access to that socket. Ensure the two pinned images below are already available locally. The runner forbids image pulls.

| Purpose | Image |
| --- | --- |
| Issuer | `ghcr.io/dexidp/dex@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab` |
| Verifier | `python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2` |

Prepare a trusted local directory with exactly one wheel for each version in [requirements-identity.txt](../harness/requirements-identity.txt). The wheels must support Linux, Python 3.12 and the architecture of the selected Python image. Verify their provenance separately. The runner checks package filenames and versions. It installs the supplied wheels without an index or dependency downloads.

## Run

```sh
umask 077
: "${WHEEL_DIR:?Set WHEEL_DIR to the absolute trusted wheel directory}"
python3 -B -S core/tests/dex_rotation.py --wheels "$WHEEL_DIR"
```

The runner calls the local provider's preparation function in an empty temporary folder. It uses a fresh TLS leaf, synthetic credentials and a temporary SQLite database. Dex listens only on 127.0.0.1 port 15556 inside a container created with `--network none`. The verifier joins that exact container's network namespace. It requires loopback to be the only active interface. The runner publishes no ports and mounts no host directories. It streams separate inputs over stdin into private temporary container storage. The verifier receives the public TLS leaf, one fresh synthetic login, the local client secret, the harness source needed for login and the supplied wheels.

The rehearsal uses a 12-second signing interval and a 30-second ID token lifetime. These short settings apply only to the disposable issuer. The [verifier](../core/tests/dex_rotation_probe.py) requires all of the following.

1. The existing issuer probe validates discovery, a fresh browser authorization-code exchange and the first signed ID token.
2. A new signing key verifies a fresh login for the same subject. Verification of that token with the previous key must raise an invalid-signature error.
3. The first key ID disappears from the published key set and the issuer probe refuses to select it. Verification with the retained original key must separately reject the expired first token.
4. A final fresh login verifies for the same subject using a current key.

The verifier allows 110 seconds for these observations. The operator runner limits the entire verifier invocation, including offline wheel installation, to 145 seconds. A successful run exits zero and reports only fixed checks. A blocked run exits one with the stage where observation stopped. Treat any missing check as inconclusive. The runner requests removal of both containers by their exact IDs on exit. After an abrupt host termination, review the specific temporary containers before cleanup. Keep profiles, signing material, token bodies and raw logs out of evidence.

## Test without Docker

```sh
python3 -B -S -W error -m unittest discover -s core/tests -p 'test_dex_rotation.py'
```

These tests replace Docker, issuer responses and time. They exercise stale keys, invalid signature handling, expiry, subject continuity, network selection, profile separation and cleanup. They do not establish that Dex rotated a key.
