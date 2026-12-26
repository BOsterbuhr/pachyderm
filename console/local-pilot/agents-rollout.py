"""Add the Agents workspace to the existing Docker Desktop Console. Dry run by default."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "agent-manager/harness"))
from pach_harness import native_pilot, pach_auth
from pach_harness.dispatch_demo import PilotCluster, SCOPE
from pach_harness.live_pach import _encode, _require


CONFIG = "pam-agents-envoy"
STATE = "pam-agents-state"
LABELS = {"pam": "local-agents"}
MARKER = "pam.local/agents-config"
MODEL = "pam-studio-model:qwen25-05b"
RESTRICTED = dict(allowPrivilegeEscalation=False, readOnlyRootFilesystem=True, capabilities={"drop": ["ALL"]})


def _sidecars(studio_image):
    def mount(name, path, readonly=True):
        return dict(name=name, mountPath=path, readOnly=readonly)

    def container(name, image, mounts, memory):
        return dict(name=name, image=image, imagePullPolicy="Never", securityContext=RESTRICTED,
                    volumeMounts=mounts, resources=dict(requests=dict(cpu="50m", memory="64Mi"),
                                                       limits=dict(memory=memory)))

    volumes = [
        dict(name="state", persistentVolumeClaim={"claimName": STATE}),
        dict(name="chat-ingress", secret=dict(secretName="pam-chat-ingress", defaultMode=0o440, optional=True)),
        dict(name="native", secret=dict(secretName="pam-agents-native", defaultMode=0o440)),
        dict(name="astra", secret=dict(secretName="pam-agents-astra", defaultMode=0o440, optional=True,
                                       items=[dict(key="api-key", path="api-key")])),
        dict(name="studio-tmp", emptyDir=dict(medium="Memory", sizeLimit="32Mi")),
        dict(name="model-tmp", emptyDir=dict(medium="Memory", sizeLimit="32Mi")),
    ]
    studio = container("studio", studio_image, [
        mount("chat-ingress", "/chat-ingress"), mount("native", "/native"), mount("astra", "/astra"), mount("state", "/data", False),
        mount("studio-tmp", "/tmp", False)], "384Mi")
    probe = ("from http.client import HTTPConnection; c=HTTPConnection('127.0.0.1',18449,timeout=2); "
             "c.request('GET','/health'); raise SystemExit(c.getresponse().status!=200)")
    studio["readinessProbe"] = {"exec": {"command": ["python3", "-B", "-S", "-c", probe]},
                                "periodSeconds": 5, "timeoutSeconds": 4}
    model = container("model", MODEL, [mount("model-tmp", "/tmp", False)], "1152Mi")
    return [studio, model], volumes


def _patch(deployment, console_image, studio_image, gateway):
    for image, repo in [(console_image, "pam-console"), (studio_image, "pam-studio")]:
        _require(re.fullmatch(repo + r":agents-[a-zA-Z0-9._-]{1,100}", image), "Expected local Agents tag")
    meta, spec = deployment["metadata"], deployment["spec"]
    template = spec["template"]
    pod = deepcopy(template["spec"])
    labels = {"app": "console", "pam": "local-console"}
    _require(meta["namespace"] == SCOPE and meta["name"] == "console" and meta["labels"] == labels
             and template["metadata"]["labels"] == labels and spec["replicas"] == 1
             and not meta.get("deletionTimestamp"), "Unexpected Console deployment")
    sc = pod["securityContext"]
    _require(pod["automountServiceAccountToken"] is False and pod["enableServiceLinks"] is False
             and not pod.get("hostNetwork") and not pod.get("shareProcessNamespace")
             and pod["nodeSelector"]["kubernetes.io/hostname"] == "desktop-worker"
             and sc["runAsNonRoot"] and sc["runAsUser"] == sc["runAsGroup"] == sc["fsGroup"] == 1000
             and sc["seccompProfile"]["type"] == "RuntimeDefault", "Unexpected pod privileges")
    annotations = template["metadata"].get("annotations", {})
    extra, mounts = _sidecars(studio_image)
    previous = MARKER in annotations
    expected = {"console", "review", "gateway"} | ({"studio", "model"} if previous else set())
    _require({c["name"] for c in pod["containers"]} == expected, "Unexpected Console containers")
    containers = [c for c in pod["containers"] if c["name"] not in ("studio", "model")]
    console, = [c for c in containers if c["name"] == "console"]
    _require(console["imagePullPolicy"] == "Never" and console["image"].startswith("pam-console:"),
             "Unexpected Console image")
    console["image"] = console_image
    flag = "REACT_APP_RUNTIME_AGENTS"
    console["env"] = [e for e in console["env"] if e["name"] != flag] + [dict(name=flag, value="true")]

    managed = {v["name"] for v in mounts}
    existing = {v["name"]: v for v in pod["volumes"]}
    expected_volumes = (managed, managed - {"chat-ingress"}) if previous else (set(),)
    _require((managed & existing.keys()) in expected_volumes, "Unexpected managed volumes")
    if "chat-ingress" in existing:
        _require(existing["chat-ingress"]["secret"]["secretName"] == "pam-chat-ingress", "Unexpected chat ingress")
    if previous:
        _require(existing["state"]["persistentVolumeClaim"]["claimName"] == STATE, "Unexpected state claim")
    for role in ("client", "relay"):
        _require(re.fullmatch("pam-console-" + role + "(-[a-f0-9]{12})?", existing[role]["secret"]["secretName"]),
                 "Unexpected Console identity mount")
    oauth, = [v for v in console["env"] if v["name"] == "OAUTH_CLIENT_SECRET"]
    _require(oauth["valueFrom"]["secretKeyRef"]["name"] == existing["client"]["secret"]["secretName"],
             "Unexpected Console OAuth client")
    config = existing["config"]["configMap"]
    _require(config["name"] == (CONFIG if previous else "pam-console-envoy"), "Unexpected proxy config")
    config["name"] = CONFIG
    # Preserve all rotated review identities, OAuth references and unrelated pod settings.
    prefix = "/spec/template"
    return [
        dict(op="test", path="/metadata/resourceVersion", value=meta["resourceVersion"]),
        dict(op="add", path="/spec/strategy", value=dict(type="Recreate")),
        dict(op="add", path=prefix + "/metadata/annotations",
             value=annotations | {MARKER: sha256(gateway.encode()).hexdigest()}),
        dict(op="replace", path=prefix + "/spec/containers", value=containers + extra),
        dict(op="replace", path=prefix + "/spec/volumes",
             value=[v for name, v in existing.items() if name not in managed] + mounts),
    ]


def _get(cluster, name):
    raw = cluster.call("get", name, "--ignore-not-found", "-o", "json")
    if not raw.strip():
        return None
    obj = json.loads(raw)
    meta = obj["metadata"]
    _require(meta["labels"] == LABELS and not meta.get("deletionTimestamp"), "Refusing unrelated resource")
    return obj


def _resources(cluster, gateway):
    claim = _get(cluster, "pvc/" + STATE)
    desired = dict(accessModes=["ReadWriteOnce"], storageClassName="standard",
                   resources={"requests": {"storage": "512Mi"}})
    if not claim:
        yield "create", dict(apiVersion="v1", kind="PersistentVolumeClaim",
                             metadata=dict(name=STATE, labels=LABELS), spec=desired)
    else:
        _require(all(claim["spec"].get(k) == v for k, v in desired.items()), "Unexpected state claim")
    cm = _get(cluster, "configmap/" + CONFIG)
    data = {"envoy.yaml": gateway}
    meta = dict(name=CONFIG, labels=LABELS)
    if not cm:
        yield "create", dict(apiVersion="v1", kind="ConfigMap", metadata=meta, data=data)
    elif cm["data"] != data:
        _require(set(cm["data"]) == {"envoy.yaml"} and not cm.get("binaryData"), "Unexpected gateway config")
        meta["resourceVersion"] = cm["metadata"]["resourceVersion"]
        yield "replace", dict(apiVersion="v1", kind="ConfigMap", metadata=meta, data=data)


def rollout(root, console_image, studio_image, apply):
    cluster = PilotCluster(root, "pam-d-0000000000")
    cli, _, admin = native_pilot._admin(root)
    roles = pach_auth._read(cli, "auth", "get", "project", "pam-agents", token=admin)
    _require("user:reviewer@pam.local: [projectViewer]" in roles.splitlines(), "Missing local project viewer")
    _require(cluster.call("get", "secret/pam-agents-native", "-o", "jsonpath={.metadata.labels.pam}")
             == b"local-agents", "Unexpected publisher identity")
    gateway = (HERE / "envoy.yaml").read_text()
    _require("/agent-studio/v1" in gateway and "18449" in gateway, "Missing local Agents route")
    deployment = json.loads(cluster.call("get", "deployment/console", "-o", "json"))
    patch = _patch(deployment, console_image, studio_image, gateway)
    resources = list(_resources(cluster, gateway))
    # Keep the current deployment settings off the command line and out of shell history.
    with tempfile.TemporaryDirectory(prefix="pam-rollout-") as tmp:
        path = Path(tmp) / "patch.json"
        path.write_text(json.dumps(patch))
        for dry in ([True, False] if apply else [True]):
            flags = ["--dry-run=server"] if dry else []
            for verb, obj in resources:
                cluster.call(verb, "-f", "-", "-o", "name", *flags, data=_encode(obj))
            cluster.call("patch", "deployment/console", "--type=json", "--patch-file", str(path),
                         "-o", "name", *flags)
    if apply:
        cluster.call("rollout", "status", "deployment/console", "--timeout=90s")
        print("Console rollout ready. Restart the localhost:4000 port-forward after a pod replacement.")
    else:
        print("Server dry run passed. Use --apply to deploy to docker-desktop / pam-e237-pilot.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--console-image", required=True)
    parser.add_argument("--studio-image", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    rollout(args.runtime.resolve(strict=True), args.console_image, args.studio_image, args.apply)
