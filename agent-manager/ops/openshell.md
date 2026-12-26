# OpenShell broker for the synthetic pilot

[LiveOpenShell](../harness/pach_harness/live_shell.py) runs one application-owned Python step per fresh sandbox. The trusted host authorizes the attempt, resolves the PFS input, checks the result schema and submits any permitted PPS action. A child gets its own input and returns one JSON value. It has no direct PFS, PPS, sibling, cluster or model access.

**Scope of B04 and B21.** This is the Python harness's CLI transport for a dedicated, single-writer Docker or MicroVM gateway. The [Go 1.26 smoke client](../core/openshell/README.md) separately passed the 0.1.10 health check, VM execution and inventory deletion. Multi-tenant operation, durable manager leases, independent background reaping and storage-level erasure checks remain separate work. A successful gateway probe establishes connectivity. Only a successful `run()` verifies execution and disappearance from the OpenShell inventory.

## Qualify the runtime

Use matching [OpenShell 0.1.10 binaries](https://github.com/ai-openshell/openshell/releases/tag/v0.1.10) and verify the release checksums. Pin the CLI, gateway and Docker driver together. The [0.1.10 gateway](https://github.com/ai-openshell/openshell/blob/v0.1.10/crates/openshell-gateway/Cargo.toml) includes Docker. The [0.1.14 gateway](https://github.com/ai-openshell/openshell/blob/v0.1.14/crates/openshell-gateway/src/docker.rs) launches an external Docker driver that the tested macOS release archive omitted. The adapter rejects version drift.

The Docker Linux kernel needs enabled Landlock ABI 3 or higher and the OpenShell seccomp prerequisites. A Docker Desktop VM supplies that kernel on macOS. Check the [support matrix](https://docs.nvidia.com/openshell/v0.1.10/about/support-matrix) and [runtime prerequisites](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/sandboxes/runtimes). If provisioning reports a Landlock ABI failure, use a qualified Docker host. Keep the policy and mandatory runtime checks intact.

The application image must be reviewed, pinned by digest and free of credentials, custom startup hooks, host mounts, declared volumes and providers. The pilot targets a Python 3.12 slim Bookworm image with Bash, `/usr/bin/sleep`, `/usr/bin/env`, `python3` on PATH and writable `/tmp` for UID and GID 1500. Use an explicit reference such as `docker.io/library/python@sha256:<64 lowercase hex digits>`. Verify the selected platform and image digest in the engine before the run. CLI sandbox metadata alone cannot attest to the image bytes.

## Bring up an isolated Docker gateway

These are operator steps for a new disposable pilot. Use an absolute path to a new private directory for `PAM_SHELL_HOME`, a verified binary directory for `PAM_SHELL_BIN`, and an explicit dedicated Docker socket. The gateway has full control of that daemon. Keep certificates, logs and state out of source control. Reserve loopback port 17670. Do not point the pilot at a shared daemon or an existing OpenShell setup.

Set the two variables in both terminals. The following first-terminal commands create new local certificates and a private configuration. Supply the exact Docker socket path in `PAM_DOCKER_SOCKET`. The example uses Docker Desktop bridge networking for the supervisor. Other hosts need a supervisor callback route that preserves mTLS. The workload remains on Docker's isolated network.

```sh
set -eu
umask 077
: "${PAM_SHELL_HOME:?}" "${PAM_SHELL_BIN:?}" "${PAM_DOCKER_SOCKET:?}"
test -S "$PAM_DOCKER_SOCKET"
mkdir -m 700 "$PAM_SHELL_HOME"
gateway="$PAM_SHELL_BIN/openshell-gateway"
tls="$PAM_SHELL_HOME/.local/state/openshell/tls"
env -i HOME="$PAM_SHELL_HOME" PATH=/usr/bin:/bin "$gateway" generate-certs \
  --output-dir "$tls" --server-san host.docker.internal --server-san host.openshell.internal
cat > "$PAM_SHELL_HOME/gateway.toml" <<TOML
[openshell]
version = 2
[openshell.gateway]
bind_address = "127.0.0.1:17670"
compute_driver = "docker"
guest_tls_ca = "$tls/ca.crt"
[openshell.drivers.docker]
socket_path = "$PAM_DOCKER_SOCKET"
sandbox_label = "pam-pilot"
supervisor_network_mode = "bridge"
persist_workspace = false
enable_bind_mounts = false
TOML
env -i HOME="$PAM_SHELL_HOME" PATH=/usr/bin:/bin "$gateway" \
  --config "$PAM_SHELL_HOME/gateway.toml" --enable-mtls-auth true \
  --db-url "sqlite:$PAM_SHELL_HOME/openshell.db"
```

In the second terminal register this gateway once under the same private home. The pilot uses the explicit `default` workspace on this dedicated gateway. Keep other administrators and clients out while it runs. The CLI addresses exec and delete by name, so a concurrent administrator could replace the target between an identity check and a command.

```sh
env -i HOME="$PAM_SHELL_HOME" PATH=/usr/bin:/bin "$PAM_SHELL_BIN/openshell" \
  gateway add https://127.0.0.1:17670 --local --name pam-pilot
```

## Select a MicroVM gateway

Use `driver="vm"` explicitly for a separate gateway with the verified `openshell-driver-vm` 0.1.10 executable, compatible guest runtime and host virtualization. The adapter never switches drivers on failure. Use a private state directory, no host binds and a trusted bootstrap image. The guest kernel must pass OpenShell isolation checks. The Docker resource flags have no effect in this mode. Set the limits in the gateway before creating any sandbox.

The following fragment replaces the Docker sections. Supply absolute paths, a trusted image and the matching local TLS and JWT signing materials as described in the [MicroVM configuration](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/gateways/configuration#microvm). Register the new loopback endpoint once with `gateway add https://127.0.0.1:17671 --local --name pam-vm` from the dedicated CLI home. In the probe below change the gateway to `pam-vm` and pass `driver="vm"`.

```toml
[openshell]
version = 2
[openshell.gateway]
bind_address = "127.0.0.1:17671"
compute_driver = "vm"
guest_tls_ca = "/absolute/private/tls/ca.crt"
[openshell.drivers.vm]
state_dir = "/absolute/private/vm-state"
driver_dir = "/absolute/verified/bin"
default_image = "docker.io/library/python@sha256:<reviewed digest>"
vcpus = 1
mem_mib = 768
overlay_disk_mib = 1024
sandbox_uid = 1500
sandbox_gid = 1500
```

## Verify a step

From `agent-manager/harness` use Python 3.11+ with `PAM_SHELL_BIN`, `PAM_SHELL_HOME` and `PAM_SHELL_IMAGE` exported. Keep the host's normal HOME separate from the CLI home.

```python
import os
from pathlib import Path
from pach_harness.live_shell import LiveOpenShell

broker = LiveOpenShell(
    cli=Path(os.environ["PAM_SHELL_BIN"]) / "openshell",
    home=os.environ["PAM_SHELL_HOME"],
    gateway="pam-pilot",
    image=os.environ["PAM_SHELL_IMAGE"],
)
print(broker.probe())
smoke = broker.run()
assert smoke["result"] == {"ok": True, "uid": 1500, "gid": 1500}
assert smoke["deleted"]
step = broker.run(
    source="import json, sys\nprint(json.dumps(len(json.load(sys.stdin)['note'].split())))",
    payload={"note": "Synthetic pilot note"},
)
assert step["result"] == 3 and step["deleted"]
assert smoke["sandbox_id"] != step["sandbox_id"]
```

The application owns `source`. Never forward a model response, repository file or user-supplied script into this argument. Bound the projected synthetic JSON at the caller and validate the returned type and schema before publishing it or authorizing another action. Keep the sandbox name and ID, image digest, policy digest, revision, step digest and deletion result with the host's attempt record. The step digest covers the serialized source and payload. The policy digest covers the exact authored policy bytes.

| Check | Behavior |
| --- | --- |
| Target | Absolute CLI, dedicated HOME, explicit local user registration, verified mTLS loopback endpoint, healthy pinned gateway and selected driver. No ambient gateway, provider or cluster settings. |
| Admission | Preflight the policy offline, create a labeled sandbox, verify ID and workspace, Ready phase, effective sandbox policy, matching revision and no providers. Repeat checks after execution. |
| Isolation | Require Landlock, deny network by omitting all rules, disable automatic providers and shell login, exclude the working directory, allow writes only to `/tmp` and `/dev/null`. The runtime adds [baseline controls](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/policies/default-policy). The guest also rejects visible worker markers and clears its environment. A Python audit hook catches accidental socket use by trusted code. |
| Transfer | Use bounded stdin and stdout only. No filename, URL, bucket, repo mount, archive, file link, inherited worker environment or external credential is an input channel. The host retains sole authority for project and artifact resolution. |
| Limits | 64 KiB combined JSON input and 64 KiB output, 10 CPU seconds, 15 seconds remote command time and 25 seconds local exec timeout. Docker requests 1 CPU and 256 MiB. The VM example requests 1 vCPU and 768 MiB. Provisioning allows 120 seconds without progress and a 180-second local cap. An idle main process exits after 180 seconds. |
| Failure | Reject nonzero exits, oversized streams, ambiguous JSON, missing policy evidence and identity changes. Never retry the step locally. Run cleanup on success, failure and Python interruption. A killed process needs recovery. |

## Recover a failed attempt

The broker creates a `pam-<15 hex digits>.pending` record before create and adds the sandbox ID once known. The independent ownership nonce distinguishes a lost create response from a name collision. If the original process has stopped, reconstruct the broker using the same settings and call `broker.reap(name)` for that one pending record. It checks the registration, workspace, name, label and known ID before deletion. It polls the complete inventory for disappearance. A mismatch, unreadable inventory, additional page or timeout leaves the marker for an operator. A rejected create with no ID and no observed sandbox is ambiguous. Confirm the rejection in the gateway's records before archiving its marker.

Verify any remaining Docker resources, volumes or VM overlays independently using the recorded identity. A disappearing inventory entry cannot prove physical storage erasure. Preserve the gateway state until reconciliation finishes. Stop only the foreground gateway started for this pilot. Keep any unresolved evidence private. Never delete resources by prefix.

## Offline regression tests

```sh
python3 -B -W error -m unittest discover -s tests -p test_live_shell.py
```

The tests use command doubles and isolated Python subprocesses. They exercise cancellation, partial inventories, lost create responses, restart, ownership conflicts, redacted errors, limits and guest restrictions. They cannot qualify the host kernel or prove live isolation. Consult the [0.1.10 lifecycle](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/sandboxes/overview), [gateway configuration](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/gateways/configuration) and [policy schema](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/policies/schema) before changing the pinned pair.
