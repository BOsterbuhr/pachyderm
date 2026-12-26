# OpenShell Go SDK qualification

B04 checks one synthetic command on the dedicated Apple silicon pilot. The
[Go SDK guide](https://docs.nvidia.com/openshell/v0.1.10/sdk/go) specifies
Go 1.26 or newer. This standalone module pins
[SDK v0.1.10](https://github.com/ai-openshell/sdk-go/tree/v0.1.10) and
checks for a healthy [0.1.10 gateway](https://github.com/ai-openshell/openshell/releases/tag/v0.1.10)
with exactly one compute driver, `vm` backed by `openshell-driver-vm` 0.1.10.
The binary rejects replacement modules and version drift.

## Offline checks

Run from this directory. The initial download uses the public module proxy.
With a populated cache, the remaining commands can run with `GOPROXY=off`.
Tests use temporary fixtures and in-memory SDK interfaces.

```sh
export GOWORK=off
go mod download
go mod verify
go test -mod=readonly ./...
go test -race -mod=readonly ./...
go vet ./...
```

## Operator check

Follow the [pilot preflight](../../ops/integration.md) and
[VM setup](../../ops/openshell.md) first. Keep the existing gateway exclusive to
one operator. The SDK addresses execution and deletion by name, so a concurrent
administrator could replace the VM after ownership verification. Confirm the
pinned image in the VM runtime and resolve any existing pending attempts first.

Use the absolute private pilot directory in `RUNTIME`. The CLI home and
client key must be owner-only. The client reads the local `pam-vm` registration
under `$RUNTIME/home/.config/openshell/gateways` and requires the exact
`https://127.0.0.1:17671` endpoint. The [gateway discovery helper](https://github.com/ai-openshell/sdk-go/tree/v0.1.10/openshell/v1/gateway)
rejects mTLS registrations in this release. The [SDK client](https://github.com/ai-openshell/sdk-go/blob/v0.1.10/openshell/v1/client.go)
takes the registration's explicit CA, client certificate and key paths.
Keep that identity on the host.

```sh
set -eu
umask 077
: "${RUNTIME:?supply the private pilot directory}"
export GOWORK=off
go build -mod=readonly -o "$RUNTIME/pam-openshell-smoke" .
env -i HOME="$RUNTIME/home" PATH=/usr/bin:/bin \
  "$RUNTIME/pam-openshell-smoke" --check-gateway "$RUNTIME/home"
env -i HOME="$RUNTIME/home" PATH=/usr/bin:/bin \
  "$RUNTIME/pam-openshell-smoke" --synthetic-only "$RUNTIME/home"
```

The first call checks gateway health and versions. The second creates a fresh
labeled VM in `default` using a digest-pinned Python image and mandatory Landlock.
It checks readiness, ownership, providers and the effective deny-network policy
before and after a fixed command that verifies UID and GID 1500 and checks for
selected worker credentials and mounts. It accepts only the expected output.
There is no input for user code, model content or deployment credentials.

After a confirmed create, errors and interrupts also trigger bounded cleanup.
Success requires the expected deletion receipt, a missing sandbox on lookup
and absence of both its name and ID from the paginated workspace inventory.
This checks the gateway inventory. Physical overlay erasure, credential
absence beyond the named checks and multi-tenant isolation require separate evidence.

A lost create reply, forced exit or unconfirmed cleanup can leave
`$RUNTIME/home/pam-<random>.pending`. Stop before another attempt. Keep the
marker private and use the [single-attempt recovery procedure](../../ops/openshell.md#recover-a-failed-attempt)
after verifying the original process has stopped. Never delete by prefix.
Removing the built binary after reconciliation leaves the existing CLI
transport and gateway configuration unchanged.
