"""Local evidence only. Read-only unless --probe-network-policy is specified.

Use the prepared Docker Desktop pilot, including when pachd is paused. The
optional probe creates two temporary tokenless pods on desktop-worker using
the cached Python digest, plus one NetworkPolicy at a time. It contacts only
its own synthetic listener. Exit 2 means a complete local check with release
on hold. Exit 1 means incomplete evidence. Inspect any remaining resources
labelled pam.pachyderm.io/network-probe before trying again.

Use --check-anonymous only with a verified pilot port forward on 127.0.0.1:30650.
It checks token-free whoami there. Service configuration, role bindings and
bootstrap flags alone cannot establish effective PFS or S3 access.
"""
import argparse
from contextlib import ExitStack
import ipaddress
import json
from pathlib import Path
import re
import secrets
import subprocess
import time

from . import pach_auth
from .dispatch_pach import PYTHON_IMAGE, SCOPE


_NODE = "desktop-worker"
_LABEL = "pam.pachyderm.io/network-probe"
_ROLE = "pam.pachyderm.io/role"
_CRD = "sandboxes.agents.x-k8s.io"
_ID = "jsonpath={.metadata.uid}"

# A control and a candidate listener in the same process. Each fresh connection
# must see this run's marker. No HTTP, credentials, DNS or other network targets.
_LISTEN = """
import select, socket, sys
listeners = [socket.create_server(("0.0.0.0", p)) for p in (8801, 8802)]
while True:
    for listener in select.select(listeners, [], [])[0]:
        with listener.accept()[0] as conn:
            try:
                conn.sendall(sys.argv[1].encode())
            except OSError:
                pass
"""
_CONNECT = """
import socket, sys
def read(port):
    try:
        conn = socket.create_connection((sys.argv[1], port), timeout=0.8)
    except (TimeoutError, ConnectionRefusedError):
        return "blocked"
    with conn:
        if conn.makefile("rb").read(64) != sys.argv[2].encode():
            raise SystemExit(1)
        return "open"
print(read(8801), read(8802), read(8801))
"""


class Hold(RuntimeError):
    """Only fixed reason codes cross the CLI boundary."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


class Pilot:
    def __init__(self, runtime):
        self.root = Path(runtime).resolve(strict=True)

    def call(self, *args, namespace=SCOPE, body=None):
        cmd = [str(self.root / "bin/kubectl"), "--kubeconfig", str(self.root / "kube/config"),
               "--context", "docker-desktop", "--namespace", namespace, *args]
        result = subprocess.run(cmd, env={"HOME": str(self.root)}, capture_output=True,
                                input=json.dumps(body).encode() if body is not None else b"",
                                timeout=60)
        require(result.returncode == 0, "kubectl_failed")
        return result.stdout.strip()

    def get(self, target, namespace=SCOPE, *, optional=False):
        flags = ["--ignore-not-found"] if optional else []
        raw = self.call("get", target, *flags, "-o", "json", namespace=namespace)
        if not raw and optional:
            return {}
        return json.loads(raw)

    def verify(self):
        server = self.call("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
        require(re.fullmatch(rb"https://(kubernetes\.docker\.internal|127\.0\.0\.1|localhost):[0-9]+",
                             server), "unexpected_api_server")
        deployment = self.get("deployment/pachd")
        meta = deployment["metadata"]
        require(meta["namespace"] == SCOPE and not meta.get("deletionTimestamp")
                and meta["annotations"]["meta.helm.sh/release-name"] == SCOPE
                and meta["annotations"]["meta.helm.sh/release-namespace"] == SCOPE,
                "unexpected_release")
        node = self.get("node/" + _NODE)
        require(node["metadata"]["labels"]["kubernetes.io/hostname"] == _NODE
                and _ready(node), "worker_unavailable")
        return deployment

    def exposure(self, deployment, pods):
        services = self.get("services")["items"]
        require(any(s["metadata"]["name"] == "pachd" for s in services), "missing_pachd_service")
        bindings = self.get("rolebindings")["items"]
        workloads = self.get("deployments,statefulsets,daemonsets,replicationcontrollers")["items"]
        templates = [w["spec"]["template"]["spec"] for w in workloads]
        pachd = deployment["spec"]["template"]["spec"]
        return {
            "auth_bootstrap_requested": any(
                e["name"] == "ACTIVATE_AUTH" and e.get("value") == "true"
                for c in pachd["containers"] for e in c.get("env", [])),
            "anonymous_whoami": "not_tested",
            "direct_native_access_qualified": False,
            "services_with_external_endpoints": sum(
                s["spec"].get("type") in ("NodePort", "LoadBalancer") or bool(s["spec"].get("externalIPs"))
                or any(p.get("nodePort") for p in s["spec"].get("ports", [])) for s in services),
            "ingresses": len(self.get("ingresses")["items"]),
            "pods_with_host_network_or_port": sum(
                bool(p["spec"].get("hostNetwork")) or any(
                    port.get("hostPort") for c in p["spec"]["containers"] for port in c.get("ports", []))
                for p in pods),
            "namespace_rolebindings_to_anonymous": sum(any(
                (s["kind"], s["name"]) in {("User", "system:anonymous"), ("Group", "system:unauthenticated")}
                for s in binding.get("subjects", [])) for binding in bindings),
            "templates_without_explicit_automount_opt_out":
                sum(t.get("automountServiceAccountToken") is not False for t in templates),
            "templates_with_secret_references": sum(_secret(t) for t in templates),
        }

    def inventory(self):
        deployment = self.verify()
        crd = self.get("crd/" + _CRD, optional=True)
        established = (any(c["type"] == "Established" and c["status"] == "True"
                           for c in crd.get("status", {}).get("conditions", []))
                       and any(v.get("served") for v in crd.get("spec", {}).get("versions", [])))
        controller = False
        if self.get("namespace/agent-sandbox-system", optional=True):
            pods = self.get("pods", "agent-sandbox-system")["items"]
            controller = any(_ready(p) and p["status"]["phase"] == "Running"
                             and any("/agent-sandbox-controller" in c["image"]
                                     for c in p["spec"]["containers"]) for p in pods)
        # Names indicate possible providers only. They never establish enforcement.
        agents = self.get("daemonsets", "kube-system")["items"]
        hints = sorted(a["metadata"]["name"] for a in agents if a["metadata"]["name"] in
                       {"kindnet", "cilium", "calico-node", "kube-flannel-ds", "antrea-agent"})
        pods = self.get("pods")["items"]
        policies = self.get("networkpolicies")["items"]
        return {
            "scope": f"docker-desktop/{SCOPE}/{_NODE}",
            "decision": "hold", "stage_authorized": False, "production_authorized": False,
            "openshell_kubernetes": {"sandbox_crd_established_and_served": established,
                                     "controller_ready": controller, "gateway_qualified": False},
            "macos_microvm": "separate_not_tested",
            "pilot_exposure": self.exposure(deployment, pods),
            "pilot_pods": len(pods),
            "pods_with_projected_tokens": sum(_token(p["spec"]) for p in pods),
            "pods_without_explicit_automount_opt_out":
                sum(p["spec"].get("automountServiceAccountToken") is not False for p in pods),
            "network_policy": {"provider_hints": hints, "existing_policies": len(policies),
                               "existing_probe": any(_LABEL in o["metadata"].get("labels", {})
                                                     for o in pods + policies),
                               "ingress": "not_tested", "egress": "not_tested"},
        }


def _ready(obj):
    return not obj["metadata"].get("deletionTimestamp") and any(
        c["type"] == "Ready" and c["status"] == "True" for c in obj.get("status", {}).get("conditions", []))


def _token(spec):
    return any("serviceAccountToken" in source for volume in spec.get("volumes", [])
               for source in volume.get("projected", {}).get("sources", []))


def _secret(spec):
    # Count references without reading Secret resources or printing identifiers.
    for volume in spec.get("volumes", []):
        if "secret" in volume or any("secret" in s for s in volume.get("projected", {}).get("sources", [])):
            return True
    containers = spec.get("initContainers", []) + spec["containers"]
    return any(any("secretRef" in ref for ref in c.get("envFrom", []))
               or any("secretKeyRef" in e.get("valueFrom", {}) for e in c.get("env", []))
               for c in containers)


def _pod(role, marker):
    command = [_LISTEN, marker] if role == "receiver" else ["import time; time.sleep(240)"]
    container = dict(name=role, image=PYTHON_IMAGE, imagePullPolicy="Never",
                     command=["python3", "-I", "-B", "-S", "-c", *command],
                     securityContext=dict(readOnlyRootFilesystem=True, allowPrivilegeEscalation=False,
                                          capabilities={"drop": ["ALL"]}),
                     resources=dict(requests=dict(cpu="10m", memory="16Mi"), limits=dict(memory="64Mi")))
    if role == "receiver":
        container["readinessProbe"] = dict(tcpSocket=dict(port=8801), periodSeconds=1)
    return dict(containers=[container], restartPolicy="Never", activeDeadlineSeconds=240,
                nodeSelector={"kubernetes.io/hostname": _NODE}, terminationGracePeriodSeconds=1,
                securityContext=dict(runAsNonRoot=True, runAsUser=1500, runAsGroup=1500,
                                     seccompProfile=dict(type="RuntimeDefault")),
                enableServiceLinks=False, automountServiceAccountToken=False)


def _policy(direction, marker):
    selected, peer, key = (("receiver", "sender", "from") if direction == "ingress"
                           else ("sender", "receiver", "to"))

    def selector(role):
        return {"matchLabels": {_LABEL: marker, _ROLE: role}}

    return {"podSelector": selector(selected), "policyTypes": [direction.title()],
            direction: [{key: [{"podSelector": selector(peer)}],
                         "ports": [dict(protocol="TCP", port=8801)]}]}


class NetworkProbe:
    def __init__(self, pilot):
        self.pilot = pilot
        self.marker = "pam-net-" + secrets.token_hex(8)
        self.owned = {}

    def _create(self, cleanup, role, spec):
        is_pod = role in ("sender", "receiver")
        name = self.marker + "-" + role
        target = ("pod/" if is_pod else "networkpolicy/") + name
        resource = dict(apiVersion="v1" if is_pod else "networking.k8s.io/v1",
                        kind="Pod" if is_pod else "NetworkPolicy",
                        metadata=dict(namespace=SCOPE, name=name, labels={_LABEL: self.marker, _ROLE: role}),
                        spec=spec)
        uid = self.pilot.call("create", "-f", "-", "-o", _ID, body=resource).decode()
        require(uid, "creation_unknown")
        self.owned[target] = uid
        cleanup.callback(self._remove, target)
        return target

    def _check(self, target, *, optional=False):
        obj = self.pilot.get(target, optional=optional)
        if obj or not optional:
            meta = obj["metadata"]
            require(meta["uid"] == self.owned[target] and meta["namespace"] == SCOPE
                    and meta["labels"][_LABEL] == self.marker, "probe_identity_changed")
        return obj

    def _remove(self, target):
        if self._check(target, optional=True):
            kind, name = target.split("/")
            prefix, plural = (("/api/v1", "pods") if kind == "pod" else
                              ("/apis/networking.k8s.io/v1", "networkpolicies"))
            uri = f"{prefix}/namespaces/{SCOPE}/{plural}/{name}"
            options = dict(apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=self.owned[target]))
            self.pilot.call("delete", "--raw", uri, "-f", "-", body=options)
            self.pilot.call("wait", "--for=delete", target, "--timeout=30s")
        del self.owned[target]

    def _validate_pods(self):
        for role in ("sender", "receiver"):
            pod = self._check(getattr(self, role))
            spec = pod["spec"]
            require(_ready(pod) and spec["nodeName"] == _NODE and not spec.get("hostNetwork")
                    and spec["automountServiceAccountToken"] is False and not spec.get("volumes")
                    and not spec.get("initContainers") and not spec.get("ephemeralContainers")
                    and len(spec["containers"]) == 1, "unexpected_probe_pod")
            container = spec["containers"][0]
            require(container["image"] == PYTHON_IMAGE and container["name"] == role
                    and not container.get("env") and not container.get("envFrom"),
                    "unexpected_probe_container")
            if role == "receiver":
                address = ipaddress.IPv4Address(pod["status"]["podIP"])
                require(any(address in ipaddress.ip_network(cidr) for cidr in
                            ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "unexpected_pod_ip")
                self.address = str(address)

    def _sample(self, *, control=False):
        # Require two matching fresh connections with a live control on either
        # side. A failed exec, wrong response or dead listener never proves denial.
        previous = None
        for _ in range(5):
            time.sleep(0.6)
            self._validate_pods()
            reply = self.pilot.call("exec", self.sender, "-c", "sender", "--",
                                    "python3", "-I", "-B", "-S", "-c", _CONNECT, self.address, self.marker)
            require(reply in (b"open open open", b"open blocked open"), "positive_control_failed")
            if reply == previous:
                if control and reply == b"open open open":
                    return
                if not control and reply == b"open blocked open":
                    return "denial_observed"
            previous = reply
        require(not control, "baseline_or_restore_failed")
        return "still_reachable" if previous == b"open open open" else "inconclusive"

    def run(self, evidence):
        require(not evidence["existing_probe"], "inspect_existing_probe")
        with ExitStack() as cleanup:
            self.receiver = self._create(cleanup, "receiver", _pod("receiver", self.marker))
            self.sender = self._create(cleanup, "sender", _pod("sender", self.marker))
            for pod in (self.receiver, self.sender):
                self.pilot.call("wait", "--for=condition=Ready", pod, "--timeout=45s")
            self._sample(control=True)
            for direction in ("ingress", "egress"):
                with ExitStack() as rules:
                    policy = self._create(rules, direction, _policy(direction, self.marker))
                    self._check(policy)
                    observation = self._sample()
                self._sample(control=True)
                evidence[direction] = observation
        evidence["scope"] = "same_node_test_pair_only"
        evidence["cleanup"] = "confirmed"


def check(runtime, *, probe_network_policy=False, check_anonymous=False):
    pilot = Pilot(runtime)
    report = pilot.inventory()
    if check_anonymous:
        # The local auth helper supplies a fresh empty pachctl context. Only
        # exact known unauthenticated responses count as rejection.
        try:
            result = pach_auth._read(pilot.root / "bin/pachctl", "auth", "whoami")
        except pach_auth.Blocked as exc:
            require(str(exc) == "auth_inactive", "anonymous_check_incomplete")
            report["pilot_exposure"]["anonymous_whoami"] = "auth_inactive"
        else:
            require(result is None, "anonymous_check_incomplete")
            report["pilot_exposure"]["anonymous_whoami"] = "rejected"
    if probe_network_policy:
        NetworkProbe(pilot).run(report["network_policy"])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--probe-network-policy", action="store_true")
    parser.add_argument("--check-anonymous", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = check(args.runtime, probe_network_policy=args.probe_network_policy,
                       check_anonymous=args.check_anonymous)
    except (Hold, OSError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, Hold) else "unverified_cluster_response"
        print(json.dumps(dict(decision="hold", reason=reason, cleanup="unconfirmed_or_not_started")))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
