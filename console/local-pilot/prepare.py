"""Prepare the existing Docker Desktop pilot for a local Console. No saved browser sessions."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "agent-manager/harness"))
from pach_harness import archive, dispatch_demo, local_provider, native_console, native_pilot, native_setup, pach_auth
from pach_harness.pach_auth import _require

PROJECT = "pam-tree-59958b9891"
CALLBACK = "http://localhost:4000/oauth/callback/?inline=true"
LABEL = {"pam": "local-console"}


def resource(name, files):
    return dict(apiVersion="v1", kind="Secret", immutable=True,
                metadata=dict(name=name, labels=LABEL),
                data={k: base64.b64encode(v).decode() for k, v in files.items()})


def credentials(root, client):
    # Issue a short-lived local proxy identity. Only the public CA leaves this directory.
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        pins = dispatch_demo.certificates(folder, PROJECT, console_proxy=True, principals={
            "proxy": ("synthetic", PROJECT, "observer")})
        policy = dict(schema=1, principals=[dict(role="observer", tenant="synthetic",
                                                project=PROJECT, sha256=pins["proxy"])])

        def tls(role):
            return {key: (folder / role / key).read_bytes() for key in ("ca.crt", "tls.crt", "tls.key")}

        backend = tls("proxy")
        server = tls("service")
        case = root / PROJECT
        _require(not list(case.glob("tree.db-*")), "active_checkpoint")
        server.update({
            "policy.json": archive._encode(policy),
            "proxy.crt": backend["tls.crt"],
            "cluster.json": archive._read(root / "native/cluster.json", 4096),
            "review.json": archive._read(root / "native" / (PROJECT + "-review.json"), 4096),
            "tree.db": archive._read(case / "tree.db", 512 << 10),
        })
        return (resource("pam-console-client", dict(backend, client=client.encode())),
                resource("pam-console-relay", server))


def provider_patch(cluster, original, replacement):
    deployment = json.loads(cluster.call("get", "deploy/pam-dex", "-o", "json"))
    _require(deployment["metadata"]["labels"] == local_provider.LABELS
             and deployment["spec"]["template"]["spec"]["containers"][0]["image"] == local_provider.IMAGE,
             "unexpected_provider")
    volumes = deployment["spec"]["template"]["spec"]["volumes"]
    idx, = [i for i, item in enumerate(volumes) if item["name"] == "config"]
    _require(volumes[idx]["secret"]["secretName"] == original, "unexpected_provider_mount")
    pointer = f"/spec/template/spec/volumes/{idx}/secret/secretName"
    return [dict(op="test", path="/metadata/resourceVersion", value=deployment["metadata"]["resourceVersion"]),
            dict(op="test", path=pointer, value=original), dict(op="replace", path=pointer, value=replacement)]


def switch(cluster, patch):
    cluster.call("patch", "deployment/pam-dex", "--type=json", "-p", json.dumps(patch), "-o", "name")
    cluster.call("rollout", "status", "deployment/pam-dex", "--timeout=85s")


def renew(cluster, root):
    """Roll new mTLS credentials without rotating the existing Dex client."""
    deployment = json.loads(cluster.call("get", "deployment/console", "-o", "json"))
    _require(deployment["metadata"]["labels"].get("pam") == "local-console", "unexpected_console")
    spec = deployment["spec"]["template"]["spec"]
    old = {}
    for index, volume in enumerate(spec["volumes"]):
        role = volume["name"]
        if role in ("client", "relay"):
            name = volume["secret"]["secretName"]
            _require(re.fullmatch("pam-console-" + role + "(-[a-f0-9]{12})?", name), "unexpected_volume")
            obj = json.loads(cluster.call("get", "secret/" + name, "-o", "json"))
            _require(obj["immutable"] and obj["metadata"]["labels"] == LABEL, "unexpected_credential")
            old[role] = (index, name, obj)
    previous = old["client"][1]
    client = base64.b64decode(old["client"][2]["data"]["client"]).decode()
    index, = [i for i, c in enumerate(spec["containers"]) if c["name"] == "console"]
    env = spec["containers"][index]["env"]
    key, = [i for i, e in enumerate(env) if e["name"] == "OAUTH_CLIENT_SECRET"]
    _require(env[key]["valueFrom"]["secretKeyRef"]["name"] == previous, "unexpected_client")
    prefix = "/spec/template/spec"
    suffix = secrets.token_hex(6)
    patch = [dict(op="test", path="/metadata/resourceVersion", value=deployment["metadata"]["resourceVersion"]),
             dict(op="replace", path=f"{prefix}/containers/{index}/env/{key}/valueFrom/secretKeyRef/name",
                  value="pam-console-client-" + suffix)]
    for role, obj in zip(("client", "relay"), credentials(root, client), strict=True):
        obj["metadata"]["name"] += "-" + suffix
        cluster.call("create", "-f", "-", "-o", "name", data=archive._encode(obj))
        patch.append(dict(op="replace", path=f"{prefix}/volumes/{old[role][0]}/secret/secretName",
                          value=obj["metadata"]["name"]))
    cluster.call("patch", "deployment/console", "--type=json", "-p", json.dumps(patch), "-o", "name")
    cluster.call("rollout", "status", "deployment/console", "--timeout=85s")
    active = json.loads(cluster.call("get", "deployment/console", "-o", "json"))
    volumes = active["spec"]["template"]["spec"]["volumes"]
    for role, (i, name, obj) in old.items():
        _require(volumes[i]["secret"]["secretName"] == "pam-console-" + role + "-" + suffix,
                 "changed_deployment")
        cluster.remove("secret/" + name, obj["metadata"]["uid"].encode())


def verify_manager_pilot(root):
    # Match the API behind the operator's forward to the actual Kubernetes release.
    release = native_setup._deployment(root)
    cli, pinned, admin = native_pilot._admin(root)
    _require(pinned == release, "cluster_mismatch")
    config = json.loads(pach_auth._read(cli, "auth", "get-config", token=admin))
    _require(config.get("issuer") == local_provider.ISSUER and config.get("client_id") == "pam-pachd"
             and config.get("redirect_uri") == local_provider.CALLBACK
             and config.get("user_accessible_issuer_host") == local_provider.LOCAL
             and config.get("require_email_verified") is True and not config.get("localhost_issuer"),
             "issuer_config_mismatch")


def prepare(root, rollback=False, rotate=False, *, manager_only=False):
    if manager_only:
        _require(not (rollback or rotate), "fresh_install_only")
        verify_manager_pilot(root)
    cluster = dispatch_demo.PilotCluster(root, "pam-d-0000000000")
    original = next(local_provider._resources(root / "native/oidc"))
    installed = json.loads(cluster.call("get", "secret/pam-dex", "-o", "json"))
    _require(installed.get("immutable") is True and installed["data"] == original["data"],
             "unexpected_original_provider")
    if rollback:
        switch(cluster, provider_patch(cluster, "pam-console-dex", "pam-dex"))
        return
    if not manager_only:
        native_console._open_feed(root, PROJECT, host_step=False)
    if rotate:
        renew(cluster, root)
        return
    _require(not cluster.call("get", "secret,configmap,service,deploy", "-l", "pam=local-console",
                              "-o", "name").strip(), "existing_console")
    for name in ("deployment/console", "service/pachyderm-proxy", "service/pam-console-http",
                 "configmap/pam-console-envoy", "secret/pam-console-client", "secret/pam-console-dex"):
        _require(not cluster.call("get", name, "--ignore-not-found", "-o", "name").strip(), "name_in_use")
    patch = provider_patch(cluster, "pam-dex", "pam-console-dex")
    settings = json.loads(base64.b64decode(original["data"]["config.yaml"]))
    pachd, = settings["staticClients"]
    _require(pachd["id"] == "pam-pachd", "unexpected_client")
    pachd["trustedPeers"] = ["pam-console"]
    client = secrets.token_urlsafe(48)
    settings["staticClients"].append(dict(id="pam-console", name="Pachyderm Console",
                                          redirectURIs=[CALLBACK], secret=client))
    config = {k: base64.b64decode(v) for k, v in original["data"].items()}
    config["config.yaml"] = archive._encode(settings)
    gateway = dict(apiVersion="v1", kind="ConfigMap", immutable=True,
                   metadata=dict(name="pam-console-envoy", labels=LABEL),
                   data={"envoy.yaml": (HERE / "envoy.yaml").read_text()})
    clients = ((resource("pam-console-client", {"client": client.encode()}),)
               if manager_only else credentials(root, client))
    for obj in (gateway, *clients, resource("pam-console-dex", config)):
        cluster.call("create", "-f", "-", "-o", "name", data=archive._encode(obj))
    switch(cluster, patch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore-dex", action="store_true")
    mode.add_argument("--renew", action="store_true")
    mode.add_argument("--manager-only", action="store_true",
                      help="Prepare a fresh Console without the historical review checkpoint or relay.")
    args = parser.parse_args()
    os.umask(0o077)
    prepare(args.runtime.resolve(strict=True), args.restore_dex, args.renew, manager_only=args.manager_only)
    print("Dex ready. Restored original client configuration." if args.restore_dex else
          "Manager Console client and gateway configured." if args.manager_only else
          "Console client, relay and gateway configured.")
