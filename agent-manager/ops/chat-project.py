"""One-time provisioner for native conversation pipelines on the local pilot."""
import argparse
from base64 import b64encode
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))
from pach_harness import native_pilot, pach_auth
from pach_harness.dispatch_demo import PilotCluster
from pach_harness.live_pach import _encode, _require

PROJECT = "pam-chat"
SECRET = "pam-chat-ingress"
OPERATOR = "user:reviewer@pam.local"


def write(path, raw):
    with path.open("xb") as f:
        f.write(raw)


def install(root):
    cluster = PilotCluster(root, "pam-d-0000000000")
    cli, deployment, _ = native_pilot._admin(root)
    target = root / "native/chat"
    _require(not target.exists(), "Existing chat profile. Refusing to overwrite.")
    _require(not cluster.call("get", "secret/" + SECRET, "--ignore-not-found", "-o", "name"),
             "Existing ingress. Refusing to overwrite.")

    def call(*args):
        proc = subprocess.run([str(cli), "--no-color", *args], capture_output=True, timeout=40,
                              env=dict(HOME=str(root / "native"), PACH_CONFIG=str(root / "native/admin.json")))
        _require(proc.returncode == 0, "Failed " + " ".join(args[:2]))
        return proc.stdout.decode()

    _require(PROJECT not in call("list", "project", "--raw"), "Existing project")
    target.mkdir(mode=0o700)
    name = "pam-chat-writer-" + secrets.token_hex(8)
    robot = "robot:" + name
    call("create", "project", PROJECT)
    call("auth", "set", "project", PROJECT, "projectViewer,repoReader", OPERATOR)
    call("auth", "set", "project", PROJECT, "projectWriter", robot)
    token = call("auth", "get-robot-token", name, "--ttl", "720h", "--quiet").strip()
    _require(re.fullmatch("[0-9a-f]{32}", token) and
             pach_auth._read(cli, "auth", "whoami", token=token).startswith(f'You are "{robot}"\n'),
             "Unexpected native identity")
    cfg = dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=dict(
        pachd_address="grpc://127.0.0.1:30650", cluster_deployment_id=deployment, project=PROJECT,
        session_token=token))))
    write(target / "config", _encode(cfg))
    key = secrets.token_hex(32).encode()
    write(target / "ingress", key)
    obj = dict(apiVersion="v1", kind="Secret", immutable=True,
               metadata=dict(name=SECRET, labels={"pam": "local-agents"}),
               data={"key": b64encode(key).decode()})
    cluster.call("create", "-f", "-", "-o", "name", data=_encode(obj))
    print("Prepared the pam-chat project, private writer profile and Console ingress.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    install(args.runtime.resolve(strict=True))
