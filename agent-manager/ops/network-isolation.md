# Test network policy between two Docker Desktop workers

Use this operator-only check on the prepared synthetic pilot. Verify the
`docker-desktop` context and the `pam-e237-pilot` namespace and Helm release.
Both `desktop-worker` and `desktop-worker2` must be ready and schedulable.
The pachd deployment may be paused. Start in the standalone repository root
with `RUNTIME` set to the absolute path of the private pilot directory.

```sh
cd harness
python3 -B -S -m pach_harness.isolation_check --runtime "$RUNTIME" --probe-network-policy --cross-node
```

Omitting both flags gives a read-only inventory. With only
`--probe-network-policy`, both pods stay on `desktop-worker`. The command
refuses `--cross-node` alone. Only `desktop-worker2` may use `IfNotPresent`
to fetch the pinned public Python image. Allow up to 120 seconds for that
pod to become ready. The primary worker must already have the image.

## Local observations

The [recorded cross-node run](../evidence/network-workers.json) tested both placements. In each direction the candidate connection was denied during each policy test, the separate control port remained available and both ports worked again after removal. The final namespace inventory contained no labelled test pods or policies. These checks used temporary synthetic TCP listeners and no service-account token. The sandbox controller and CRD were absent.

## Read the evidence

The command tests one sender and one receiver at a time. It first sends from
`desktop-worker` to `desktop-worker2`. After deleting that pair it checks the
release, remaining probe resources and node identities before reversing the
direction with new pods. It uses the receiver's private IPv4 address and a
fresh marker. No Service or public endpoint is created.

Each entry in `network_policy.directions` records the sender and receiver
nodes, placement and credential-reference checks, controls, ingress and
egress observations and cleanup. For each pair the check follows these steps.

1. Verify the scheduled pods still have the expected UIDs, image, command,
   placement and security settings. Reject mounts, token automount, injected
   containers, explicit environment variables or image pull secrets. Require
   a 240-second deadline and no restarts. Only the receiver may have a probe,
   a TCP readiness check on port 8801 with no host override.
2. Require two successful baseline samples with both TCP ports open.
3. Apply one ingress policy to the receiver. A denial requires two consecutive
   samples with a successful connection to port 8801 before and after a blocked
   fresh connection to 8802. Delete the policy and confirm both ports reopen.
4. Repeat with only an egress policy on the sender. Check both ports again
   after deletion. Each sample rechecks both pods.

A top-level `denial_observed` requires that observation in both directions.
`still_reachable` or `inconclusive` leaves an enforcement gap. A failed
command, wrong marker or missing control never establishes denial.

Exit 2 means the check completed with release on hold, including when a
candidate port stayed reachable. Exit 1 means incomplete evidence. The host
attempts UID-checked deletion of every confirmed resource on success or
failure. After an interruption, inspect the existing resources before retrying.

```sh
"$RUNTIME/bin/kubectl" --kubeconfig "$RUNTIME/kube/config" --context docker-desktop \
  --namespace pam-e237-pilot get pods,networkpolicies -l pam.pachyderm.io/network-probe
```

Reconcile ownership before removing any residue. Do not delete by label.
The samples show observed policy convergence for these temporary TCP pairs.
Connections may succeed before the policy takes effect. Pod checks occur
after admission and cannot prevent an injected action from running before
the first check. These checks do not qualify every network route, prove
secret absence inside the runtime, or test the OpenShell gateway, sandbox
controller or macOS microVM.
Stage and production remain unauthorized.

Run `python3 -B -S -W error -m unittest tests.test_isolation_check` from
`harness` for offline checks with a simulated Kubernetes API.
