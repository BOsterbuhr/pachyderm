"""Install a single-tenant local Dex provider on the dedicated Docker Desktop pilot."""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import uuid

from .dispatch_demo import PilotCluster
from .dispatch_pach import SCOPE
from .live_pach import _encode, _json
from .native_pilot import _admin, _private
from .pach_auth import Blocked, _Parser, _read, _require


NAME = "pam-dex"
HOST = f"{NAME}.{SCOPE}.svc"
ISSUER = f"https://{HOST}:5556/dex"
LOCAL = "https://127.0.0.1:15556"
CALLBACK = "http://127.0.0.1:30657/authorization-code/callback"
IMAGE = "ghcr.io/dexidp/dex@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab"
LABELS = {"app": NAME, "pam": "local-oidc"}


def _write(path, payload):
    with path.open("xb") as f:
        f.write(_encode(payload))
        f.flush()
        os.fsync(f.fileno())


def _prepare(directory):
    directory.mkdir(mode=0o700)
    # One self-signed server leaf. No signing authority is installed on the host.
    subprocess.run(["openssl", "req", "-newkey", "rsa:3072", "-x509", "-nodes",
                    "-days", "90", "-subj", f"/CN={HOST}", "-keyout", "tls.key", "-out", "ca.crt",
                    "-addext", "basicConstraints=critical,CA:FALSE",
                    "-addext", "extendedKeyUsage=serverAuth",
                    "-addext", f"subjectAltName=DNS:{HOST},IP:127.0.0.1"],
                   cwd=directory, capture_output=True, stdin=subprocess.DEVNULL, check=True, timeout=40)
    users = []
    for name in ("reviewer", "peer"):
        password = secrets.token_urlsafe(30)
        email = name + "@pam.local"
        _write(directory / (name + ".json"), dict(password=password, email=email))
        result = subprocess.run(["htpasswd", "-niB", "-C", "12", name],
                                input=(password + "\n").encode(), capture_output=True, timeout=20, check=True)
        hashed = result.stdout.decode().strip().split(":", 1)[1]
        _require(hashed.startswith("$2") and len(hashed) == 60, "invalid_password_hash")
        users.append(dict(email=email, hash=hashed, username=name, userID=str(uuid.uuid4())))
    _write(directory / "clients.json", dict(secret=secrets.token_urlsafe(40), users=users))


def _resources(directory):
    private = _private(directory / "clients.json")
    settings = dict(issuer=ISSUER, storage=dict(type="sqlite3", config=dict(file="/data/dex.db")),
                    web=dict(https="0.0.0.0:5556", tlsCert="/config/tls.crt", tlsKey="/config/tls.key"),
                    oauth2=dict(skipApprovalScreen=True, responseTypes=["code"]),
                    expiry=dict(idTokens="5m"), logger=dict(level="error"),
                    enablePasswordDB=True, staticPasswords=private["users"],
                    staticClients=[dict(id="pam-pachd", name="Pachyderm pilot",
                                        secret=private["secret"], redirectURIs=[CALLBACK])])
    metadata = dict(name=NAME, labels=LABELS)
    cert = (directory / "ca.crt").read_bytes()
    contents = {"tls.crt": cert, "tls.key": (directory / "tls.key").read_bytes(),
                "config.yaml": _encode(settings)}
    yield dict(apiVersion="v1", kind="Secret", metadata=metadata, immutable=True,
               data={key: base64.b64encode(value).decode() for key, value in contents.items()})
    yield dict(apiVersion="v1", kind="ConfigMap", metadata=metadata, immutable=True,
               data={"ca.crt": cert.decode()})
    yield dict(apiVersion="v1", kind="PersistentVolumeClaim", metadata=metadata,
               spec=dict(accessModes=["ReadWriteOnce"], resources=dict(requests=dict(storage="128Mi"))))
    yield dict(apiVersion="v1", kind="Service", metadata=metadata,
               spec=dict(type="ClusterIP", selector=LABELS, ports=[dict(port=5556, targetPort=5556)]))
    container = dict(name="dex", image=IMAGE, command=["/usr/local/bin/dex", "serve", "/config/config.yaml"],
                     securityContext=dict(allowPrivilegeEscalation=False, readOnlyRootFilesystem=True,
                                          capabilities=dict(drop=["ALL"])),
                     volumeMounts=[dict(name="config", mountPath="/config", readOnly=True),
                                   dict(name="db", mountPath="/data"), dict(name="tmp", mountPath="/tmp")],
                     resources=dict(requests=dict(cpu="20m", memory="32Mi"), limits=dict(memory="192Mi")),
                     readinessProbe=dict(httpGet=dict(scheme="HTTPS", port=5556,
                                                       path="/dex/.well-known/openid-configuration"),
                                         periodSeconds=3))
    pod = dict(automountServiceAccountToken=False, enableServiceLinks=False,
               nodeSelector={"kubernetes.io/hostname": "desktop-worker"},
               securityContext=dict(runAsNonRoot=True, runAsUser=1001, runAsGroup=1001, fsGroup=1001,
                                    seccompProfile=dict(type="RuntimeDefault")),
               containers=[container], volumes=[dict(name="db", persistentVolumeClaim=dict(claimName=NAME)),
                                               dict(name="config", secret=dict(secretName=NAME, defaultMode=0o440)),
                                               dict(name="tmp", emptyDir=dict(sizeLimit="16Mi"))])
    yield dict(apiVersion="apps/v1", kind="Deployment", metadata=metadata,
               spec=dict(replicas=1, strategy=dict(type="Recreate"), selector=dict(matchLabels=LABELS),
                         template=dict(metadata=dict(labels=LABELS), spec=pod)))


def _patch(deployment):
    pod = deployment["spec"]["template"]["spec"]
    container, = pod["containers"]
    _require(container["name"] == "pachd" and container["image"] == "docker.io/pachyderm/pachd:2.12.2"
             and not any(v["name"] == NAME for v in pod["volumes"])
             and not any(e["name"] == "SSL_CERT_DIR" for e in container["env"]),
             "unexpected_pachd_configuration")
    base = "/spec/template/spec"
    return [
        dict(op="test", path="/metadata/resourceVersion", value=deployment["metadata"]["resourceVersion"]),
        dict(op="add", path=base + "/volumes/-", value=dict(name=NAME, configMap=dict(name=NAME))),
        # pachd propagates SSL_CERT_DIR to PPS and requires a TLS Secret if set.
        # Add one public leaf to Go's default system pool in pachd alone.
        dict(op="add", path=base + "/containers/0/volumeMounts/-",
             value=dict(name=NAME, mountPath="/etc/ssl/certs/pam-dex.crt",
                        subPath="ca.crt", readOnly=True)),
    ]


def install(root):
    cli, _, admin = _admin(root)
    _require(not json.loads(_read(cli, "auth", "get-config", token=admin)),
             "existing_auth_configuration")
    cluster = PilotCluster(root, "pam-d-0000000000")
    _require(not cluster.call("get", "deployment,service,pvc,secret,configmap", "-l", "pam=local-oidc",
                              "-o", "name").strip(), "existing_provider")
    state = _json(cluster.call("get", "rc", "-o", "json"))
    _require(all(not x["spec"]["replicas"] and not x["status"]["replicas"] for x in state["items"]),
             "pause_pipeline_workers_first")
    directory = root / "native/oidc"
    _prepare(directory)
    for resource in _resources(directory):
        cluster.call("create", "-f", "-", "-o", "name", data=_encode(resource))
    cluster.call("rollout", "status", "deployment/pam-dex", "--timeout=85s")
    trust(root)


def trust(root):
    _admin(root)
    cluster = PilotCluster(root, "pam-d-0000000000")
    provider = _json(cluster.call("get", "deployment/pam-dex", "-o", "json"))
    ca = _json(cluster.call("get", "configmap/pam-dex", "-o", "json"))
    _require(provider["metadata"]["labels"] == LABELS
             and provider["status"].get("readyReplicas") == 1
             and provider["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE
             and ca.get("immutable") is True
             and ca["data"] == {"ca.crt": (root / "native/oidc/ca.crt").read_text()},
             "unexpected_provider")
    deploy = _json(cluster.call("get", "deployment/pachd", "-o", "json"))
    cluster.call("patch", "deployment/pachd", "--type=json", "-p", json.dumps(_patch(deploy)))
    cluster.call("rollout", "status", "deployment/pachd", "--timeout=85s")


def configure(root):
    cli, _, admin = _admin(root)
    private = _private(root / "native/oidc/clients.json")
    config = dict(issuer=ISSUER, client_id="pam-pachd", client_secret=private["secret"],
                  redirect_uri=CALLBACK, scopes=["openid", "profile", "email"],
                  require_email_verified=True, user_accessible_issuer_host=LOCAL)
    live = json.loads(_read(cli, "auth", "get-config", token=admin))
    _require(not live or live == config, "existing_auth_configuration")
    if not live:
        subprocess.run([str(cli), "--no-color", "auth", "set-config", "-f", "-"], input=_encode(config),
                       env=dict(HOME=str(root / "native"), PACH_CONFIG=str(root / "native/admin.json")),
                       capture_output=True, check=True, timeout=30)
    current = json.loads(_read(cli, "auth", "get-config", token=admin))
    _require(all(current.get(k) == v for k, v in config.items() if k != "client_secret"),
             "configuration_readback_failed")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("action", choices=("install", "trust", "configure"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        root = args.runtime.resolve(strict=True)
        {"install": install, "trust": trust, "configure": configure}[args.action](root)
    except Blocked as exc:
        raise SystemExit(f"Local provider stopped ({exc})") from None
    except (KeyError, ValueError, RuntimeError, TypeError, OSError, subprocess.SubprocessError):
        raise SystemExit("Local provider operation failed. Inspect the pilot state before proceeding.") from None
    print("Local provider operation complete")


if __name__ == "__main__":
    main()
