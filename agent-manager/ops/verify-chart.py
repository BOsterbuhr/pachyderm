#!/usr/bin/env python3
"""Offline pilot preflight. Requires Helm 3 and PyYAML or Python yq with jq.

Use the archive from https://github.com/pachyderm/helmchart/releases/download/pachyderm-2.12.2/pachyderm-2.12.2.tgz
The checksum is the one published in the helmchart gh-pages index.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

SHA256 = "71d594560ef16cf839dcd2852342c752a006b06a98fef56c27fd785e19caf9e9"
PILOT = "pam-e237-pilot"
HOST_PATH = "/var/pam-e237-pilot/pachd"
PACHD = "docker.io/pachyderm/pachd:2.12.2"
WORKLOADS = {
    # controller, image, initial replicas, CPU and memory requests
    "pachd": ("Deployment", PACHD, 1, "100m", "384Mi"),
    "pachw": ("Deployment", PACHD, 0, "50m", "128Mi"),
    "pg-bouncer": ("Deployment", "docker.io/pachyderm/pgbouncer:1.16.2", 1, "25m", "32Mi"),
    "postgres": ("StatefulSet", "docker.io/pachyderm/postgresql:13.3.0", 1, "50m", "128Mi"),
    "etcd": ("StatefulSet", "docker.io/pachyderm/etcd:v3.5.12", 1, "50m", "96Mi"),
}


def require(condition, message):
    if not condition:
        raise SystemExit("Pilot check failed: " + message)


def capture(command, data=None):
    # Never forward rendered Secrets, parser context or Helm errors to the log.
    try:
        result = subprocess.run(command, input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit(f"Cannot run {command[0]} locally") from None
    require(result.returncode == 0, f"{command[0]} {command[1]} failed (output withheld)")
    return result.stdout


def manifests(rendered):
    try:
        import yaml
    except ImportError:
        return json.loads(capture(["yq", "-s", "."], rendered))
    try:
        return list(yaml.safe_load_all(rendered))
    except yaml.YAMLError:
        raise SystemExit("Invalid YAML in Helm output (details withheld)") from None


def check_workload(name, kind, spec):
    expected_kind, image, replicas, cpu, memory = WORKLOADS[name]
    require(kind == expected_kind and spec.get("replicas", 1) == replicas, name + " controller")
    pod = spec["template"]["spec"]
    require(pod.get("nodeSelector") == {"kubernetes.io/hostname": "desktop-worker"}, name + " placement")
    require(not pod.get("hostNetwork") and not pod.get("initContainers"), name + " pod settings")
    require(len(pod["containers"]) == 1, name + " containers")
    container = pod["containers"][0]
    require(not any(p.get("hostPort") for p in container.get("ports", [])), name + " host ports")
    require(container["image"] == image and container["imagePullPolicy"] == "IfNotPresent", name + " image")
    requests = container["resources"]["requests"]
    require(requests["cpu"] == cpu and requests["memory"] == memory, name + " requests")
    paths = [v["hostPath"]["path"] for v in pod.get("volumes", []) if "hostPath" in v]
    require(paths == ([HOST_PATH] if name in ("pachd", "pachw") else []), name + " host paths")
    if kind == "StatefulSet":
        claims = spec["volumeClaimTemplates"]
        require(len(claims) == 1, name + " PVC count")
        claim = claims[0]["spec"]
        require("storageClassName" not in claim and claim["resources"]["requests"]["storage"] == "1Gi",
                name + " default StorageClass claim")
    if name in ("pachd", "pachw"):
        env = {e["name"]: e.get("value") for e in container["env"]}
        require(env.get("STORAGE_BACKEND") == "LOCAL" and env.get("STORAGE_HOST_PATH") == HOST_PATH,
                name + " storage")
    if name == "pachd":
        require("ACTIVATE_AUTH" not in env and "ENTERPRISE_MEMBER" not in env, "auth or enterprise")
        expected = {
            "PACHW_MAX_REPLICAS": "1", "METRICS": "false", "LOKI_LOGGING": "false",
            "WORKER_IMAGE": "docker.io/pachyderm/worker:2.12.2", "WORKER_SIDECAR_IMAGE": PACHD,
            "WORKER_IMAGE_PULL_POLICY": "IfNotPresent", "WORKER_SERVICE_ACCOUNT": "pachyderm-worker",
        }
        for role in ("PIPELINE", "SIDECAR"):
            expected[role + "_DEFAULT_CPU_REQUEST"] = "50m"
            expected[role + "_DEFAULT_MEMORY_REQUEST"] = "128Mi"
            expected[role + "_DEFAULT_STORAGE_REQUEST"] = "128Mi"
        for key, value in expected.items():
            require(env.get(key) == value, "pachd environment " + key)


def verify(documents):
    scoped = {"ServiceAccount", "ConfigMap", "Role", "RoleBinding", "Secret",
              "Service", "Deployment", "StatefulSet", "Pod"}
    seen = set()
    workloads = set()
    for doc in documents:
        kind, meta = doc["kind"], doc["metadata"]
        name = meta["name"]
        require(kind in scoped and meta.get("namespace") == PILOT, "unexpected kind or namespace")
        require((kind, name) not in seen, "duplicate object")
        seen.add((kind, name))
        if kind == "RoleBinding":
            require(doc["roleRef"]["kind"] == "Role", "unexpected cluster role binding")
        if kind == "Service":
            spec = doc["spec"]
            require(spec.get("type", "ClusterIP") == "ClusterIP" and not spec.get("externalIPs")
                    and not any(p.get("nodePort") for p in spec["ports"]), "external service")
            if name == "pachd":
                require(any(p["port"] == 30650 and p["targetPort"] == "api-grpc-port"
                            for p in spec["ports"]), "pachd service port")
        if kind == "Pod":
            require(meta.get("annotations", {}).get("helm.sh/hook") == "test" and
                    [c["image"] for c in doc["spec"]["containers"]] == ["alpine:3.21.3"], "test hook")
        if kind in ("Deployment", "StatefulSet"):
            require(name in WORKLOADS, "unexpected workload")
            check_workload(name, kind, doc["spec"])
            workloads.add(name)
    require(workloads == set(WORKLOADS) and ("Service", "pachd") in seen, "incomplete release")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="local pachyderm-2.12.2.tgz")
    chart = parser.parse_args().archive.resolve()
    require(chart.is_file() and hashlib.sha256(chart.read_bytes()).hexdigest() == SHA256, "chart SHA256")
    options = [str(chart), "-n", PILOT, "-f", str(Path(__file__).with_name("pilot-values.yaml")),
               "--kube-version", "1.36.4"]
    capture(["helm", "lint", "--strict", *options])
    docs = manifests(capture(["helm", "template", PILOT, *options]))
    try:
        verify(docs)
    except (KeyError, TypeError, IndexError, AttributeError):
        raise SystemExit("Unexpected manifest shape (details withheld)") from None
    print(f"PASS offline Pachyderm 2.12.2 checksum, lint and {len(docs)} namespaced resources. "
          "Verify live PVC binding, node placement and PPS scheduling separately.")


if __name__ == "__main__":
    main()
