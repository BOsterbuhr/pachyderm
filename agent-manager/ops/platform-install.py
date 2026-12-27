#!/usr/bin/env python3
"""Install the standalone Agent Manager on the prepared local Docker Desktop pilot."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / ".runtime"
APP = BASE / "harness" / "pach_harness"
sys.path.insert(0, str(APP.parent))
from pach_harness.dispatch_demo import PilotCluster, certificates
from pach_harness.postgres_config import driver_payload, _WHEELS

NAME = "pam-manager"
DOCKER = ["docker", "--context", "desktop-linux"]
LABELS = {"app": NAME}
RUNTIME = ROOT / "native" / "platform"
PG = """set -eu
export PATH=/usr/lib/postgresql/13/bin:$PATH
export PGDATA=/data/pgdata
if [ ! -f "$PGDATA/PG_VERSION" ]; then
  initdb -D "$PGDATA" --username=manager --auth-local=trust --auth-host=scram-sha-256 \
    --pwfile=/db/password --encoding=UTF8 --locale=C
fi
exec postgres -D "$PGDATA" -h 127.0.0.1 -k /tmp -c shared_buffers=32MB -c max_connections=12
"""
DOCKERFILE = """FROM pam-console-relay:pilot-1
USER 0
COPY wheels /wheels
RUN python3 -m pip install --no-index --no-cache-dir /wheels/*.whl
COPY --chown=1000:1000 pach_harness /app/pach_harness
USER 1000:1000
CMD ["python3","-B","-m","pach_harness.platform_service"]
"""
ROUTE = """                        - match: {path: "/manager"}
                          redirect: {path_redirect: "/manager/", https_redirect: false}
                        - match: {prefix: "/manager/"}
                          route: {cluster: manager, timeout: 30s}
                          request_headers_to_remove: ["authorization", "cookie"]
"""
CLUSTER = """    - name: manager
      type: STRICT_DNS
      dns_lookup_family: V4_ONLY
      connect_timeout: 3s
      load_assignment:
        cluster_name: manager
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address: {address: pam-manager.pam-e237-pilot.svc.cluster.local, port_value: 8080}
"""


def build():
    driver_payload(ROOT)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        (ctx / "wheels").mkdir()
        for name in _WHEELS:
            shutil.copyfile(ROOT / "pydb" / name, ctx / "wheels" / name)
        (ctx / "Dockerfile").write_text(DOCKERFILE)
        for path in [*APP.glob("*.py"), *(APP / "platform_web").glob("*")]:
            if path.is_file() and not path.is_symlink():
                dest = ctx / "pach_harness" / path.relative_to(APP)
                dest.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(path, dest)
        digest = hashlib.sha256()
        for path in sorted(ctx.rglob("*")):
            if path.is_file():
                digest.update(str(path.relative_to(ctx)).encode())
                digest.update(path.read_bytes())
        tag = NAME + ":" + digest.hexdigest()[:16]
        subprocess.run([*DOCKER, "build", "--pull=false", "--network=none", "-t", tag, "."], cwd=tmp, check=True)
        with subprocess.Popen([*DOCKER, "save", tag], stdout=subprocess.PIPE) as stream:
            subprocess.run([*DOCKER, "exec", "-i", "desktop-worker", "ctr", "-n", "k8s.io", "images",
                            "import", "--platform", "linux/arm64", "-"], stdin=stream.stdout, check=True)
            if stream.wait():
                raise RuntimeError("Image export failed.")
        return tag


def resource(cluster, kind, name, **values):
    obj = dict(apiVersion="apps/v1" if kind == "Deployment" else "v1", kind=kind,
               metadata=dict(name=name, labels=LABELS), **values)
    old = cluster.call("get", kind, name, "--ignore-not-found", "-o", "json")
    if old and json.loads(old)["metadata"]["labels"].get("app") != NAME:
        raise RuntimeError("Existing unowned object.")
    if old and kind == "PersistentVolumeClaim":
        return
    cluster.call("apply", "--server-side", "--field-manager=pam-installer", "-f", "-", data=json.dumps(obj).encode())


def credentials(cluster):
    if not RUNTIME.exists():
        if cluster.call("get", "pvc", NAME, "--ignore-not-found", "-o", "name"):
            raise RuntimeError("Restore the previous manager profile before reinstalling.")
        RUNTIME.mkdir(mode=0o700)
        (RUNTIME / "password").write_text(secrets.token_hex(32) + "\n")
    if not (RUNTIME / "pins").is_file() or "--rotate" in sys.argv:
        with tempfile.TemporaryDirectory(dir=RUNTIME) as tmp:
            pins = certificates(Path(tmp), NAME, manager_pilot=True)
            for role in ("service", "manager", "worker"):
                shutil.copytree(Path(tmp) / role, RUNTIME / role, dirs_exist_ok=True)
            (RUNTIME / "pins").write_text(json.dumps(pins))
    config = json.loads((ROOT / "native/chat/config").read_text())
    profile = config["v2"]["contexts"]["pam"]
    if profile["project"] != "pam-chat" or profile["pachd_address"] != "grpc://127.0.0.1:30650":
        raise RuntimeError("Wrong publisher profile.")
    profile["pachd_address"] = "grpc://pachd:30650"
    private = {k: (RUNTIME / "service" / k).read_text() for k in ("tls.key", "tls.crt", "ca.crt")}
    private.update(config=json.dumps(config), pins=(RUNTIME / "pins").read_text(),
                   password=(RUNTIME / "password").read_text())
    resource(cluster, "Secret", NAME, stringData=private)
    return hashlib.sha256(json.dumps(private, sort_keys=True).encode()).hexdigest()[:16]


def install(cluster, image, stamp):
    resource(cluster, "PersistentVolumeClaim", NAME, spec=dict(accessModes=["ReadWriteOnce"],
             storageClassName="standard", resources=dict(requests=dict(storage="2Gi"))))
    ports = [dict(name=name, port=num, targetPort=num) for name, num in
             (("console", 8080), ("pps", 8081), ("private", 8082))]
    resource(cluster, "Service", NAME, spec=dict(selector=LABELS, ports=ports))
    common = dict(imagePullPolicy="Never", securityContext=dict(allowPrivilegeEscalation=False,
                  capabilities=dict(drop=["ALL"]), readOnlyRootFilesystem=True),
                  resources=dict(requests=dict(cpu="30m", memory="100Mi"), limits=dict(memory="512Mi")))
    pg = dict(common, name="db", image="docker.io/pachyderm/postgresql:13.3.0", imagePullPolicy="IfNotPresent", command=["/bin/sh", "-ec", PG],
              volumeMounts=[dict(name="data", mountPath="/data"), dict(name="db", mountPath="/db", readOnly=True),
                            dict(name="tempdb", mountPath="/tmp")])
    probe = dict(httpGet=dict(path="/health", port=8081), periodSeconds=5, failureThreshold=6)
    server = dict(common, name="manager", image=image, readinessProbe=probe, livenessProbe=probe,
                  startupProbe=dict(probe, failureThreshold=20),
                  volumeMounts=[dict(name="private", mountPath="/private", readOnly=True),
                                dict(name="temp", mountPath="/tmp")])
    volumes = [dict(name="data", persistentVolumeClaim=dict(claimName=NAME)),
               dict(name="db", secret=dict(secretName=NAME, defaultMode=0o440,
                                          items=[dict(key="password", path="password")])),
               dict(name="private", secret=dict(secretName=NAME, defaultMode=0o440)),
               dict(name="tempdb", emptyDir={}), dict(name="temp", emptyDir={})]
    pod = dict(automountServiceAccountToken=False, terminationGracePeriodSeconds=10, nodeSelector={"kubernetes.io/hostname": "desktop-worker"},
               securityContext=dict(runAsNonRoot=True, runAsUser=1000, runAsGroup=1000, fsGroup=1000,
                                    seccompProfile=dict(type="RuntimeDefault")),
               containers=[server, pg], volumes=volumes)
    template = dict(metadata=dict(labels=LABELS, annotations={"pam/credentials": stamp}), spec=pod)
    resource(cluster, "Deployment", NAME, spec=dict(replicas=1, strategy=dict(type="Recreate"),
             selector=dict(matchLabels=LABELS), template=template))
    cluster.call("rollout", "status", "deployment/" + NAME, "--timeout=90s")


def console(cluster):
    envoy = json.loads(cluster.call("get", "cm/pam-console-envoy", "-o", "json"))["data"]["envoy.yaml"]
    if envoy.count("                      routes:\n") != 1 or envoy.count("  clusters:\n") != 1:
        raise RuntimeError("Unexpected Console configuration.")
    envoy = envoy.replace("routes:\n", "routes:\n" + ROUTE).replace("clusters:\n", "clusters:\n" + CLUSTER)
    view = json.loads(cluster.call("get", "deployment/console", "-o", "json"))["spec"]["template"]["spec"]
    if view["containers"][0]["image"] != "pam-console:agents-live-1":
        raise RuntimeError("Unexpected Console base image.")
    index = subprocess.check_output([*DOCKER, "run", "--rm", "--network", "none", "--entrypoint", "/bin/cat",
                                     "pam-console:agents-live-1", "/app/frontend/build/index.html"]).decode()
    index = index.replace("</body>", '<script defer src="/manager/launch.js"></script></body>')
    name = NAME + "-envoy-" + hashlib.sha256((envoy + index).encode()).hexdigest()[:8]
    resource(cluster, "ConfigMap", name, data={"envoy.yaml": envoy, "index.html": index})
    idx = next(i for i, v in enumerate(view["volumes"]) if v["name"] == "config")
    current = view["volumes"][idx]["configMap"]["name"]
    if current == name:
        return
    if current != "pam-console-envoy" and not current.startswith(NAME + "-envoy-"):
        raise RuntimeError("Unexpected Console Envoy source.")
    path = f"/spec/template/spec/volumes/{idx}/configMap/name"
    patch = [dict(op="test", path=path, value=current), dict(op="replace", path=path, value=name)]
    if not any(m.get("name") == "config" for m in view["containers"][0]["volumeMounts"]):
        patch.append(dict(op="add", path="/spec/template/spec/containers/0/volumeMounts/-",
                          value=dict(name="config", mountPath="/app/frontend/build/index.html",
                                     subPath="index.html", readOnly=True)))
    cluster.call("patch", "deployment/console", "--type=json", "-p", json.dumps(patch))
    cluster.call("rollout", "status", "deployment/console", "--timeout=90s")


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["BUILDX_CONFIG"] = str(ROOT / "buildx")
    pilot = PilotCluster(ROOT, "pam-d-0000000000")
    install(pilot, build(), credentials(pilot))
    print("Manager ready.", flush=True)
    console(pilot)
    print("Console route ready.")
