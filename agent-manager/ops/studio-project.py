"""Prepare one new local project and a least-scope agent publisher. Run from the operator host."""
import argparse
from base64 import b64encode
import json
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

PROJECT = "pam-agents"
OPERATOR = "user:reviewer@pam.local"
IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
PIPELINE = "agent-review"
TRANSFORM = {"image": IMAGE, "cmd": ["/bin/sh", "-ec",
    "cd /pfs/agent-reports && sha256sum report.md > /pfs/out/digest.txt && wc -l -w -c report.md > /pfs/out/statistics.txt"]}
SPEC = dict(pipeline=dict(name=PIPELINE, project=dict(name=PROJECT)), transform=TRANSFORM,
            input=dict(pfs=dict(project=PROJECT, repo="agent-reports", repoType="user", name="agent-reports",
                                branch="master", glob="/report.md")),
            parallelismSpec=dict(constant="1"), outputBranch="master", datumTries="1", reprocessSpec="every_job",
            schedulingSpec=dict(nodeSelector={"kubernetes.io/hostname": "desktop-worker"}),
            resourceRequests=dict(cpu=0.05, memory="128Mi", disk="128Mi"),
            sidecarResourceRequests=dict(cpu=0.05, memory="128Mi", disk="128Mi"))
BRIEF = b"Local capacity example. The cart application has 3 replicas. The planned count is 5. Each needs 250 millicores. 400 millicores remain free. Assess capacity only. No deployment.\n"


def install(root, resume=False):
    cluster = PilotCluster(root, "pam-d-0000000000")
    cli, deployment, admin = native_pilot._admin(root)
    def call(*args, data=b""):
        proc = subprocess.run([str(cli), "--no-color", *args], input=data, capture_output=True,
                              env=dict(HOME=str(root / "native"), PACH_CONFIG=str(root / "native/admin.json")),
                              timeout=60)
        _require(proc.returncode == 0, "Failed " + " ".join(args[:2]))
        return proc.stdout
    _require(not cluster.call("get", "secret/pam-agents-native", "--ignore-not-found", "-o", "name"),
             "Existing credentials. Refusing to change them.")
    if not resume:
        _require(PROJECT.encode() not in call("list", "project", "--raw"), "Existing project")
    options = ["--project", PROJECT]
    if not resume:
        call("create", "project", PROJECT)
        for repo in ("agent-inputs", "agent-reports"):
            call("create", "repo", repo, *options)
        call("put", "file", "agent-inputs@master:/brief.txt", "--file", "-", *options, data=BRIEF)
        _require(call("get", "file", "agent-inputs@master:/brief.txt", *options) == BRIEF, "Input mismatch")
        raw = _encode(SPEC)
        cmd = ["create", "pipeline", "--file", "-", *options]
        _require(json.loads(call(*cmd, "--dry-run", "--raw", data=raw)) == SPEC, "Unexpected pipeline defaults")
        call(*cmd, data=raw)
    pipeline = json.loads(call("inspect", "pipeline", PIPELINE, "--raw", *options))
    _require(pipeline["version"] == "1" and pipeline["details"]["transform"] == TRANSFORM
             and json.loads(pipeline["effective_spec_json"]) == SPEC
             and call("get", "file", "agent-inputs@master:/brief.txt", *options) == BRIEF,
             "Unexpected pipeline revision")
    if resume:
        roles = call("auth", "get", "project", PROJECT).decode()
        name, = re.findall(r"^robot:(pam-agent-publisher-[a-f0-9]{16}): \[projectViewer\]$", roles, re.M)
        _require(f"{OPERATOR}: [projectViewer]" in roles and "pach:root: [projectOwner]" in roles,
                 "Unexpected project grants")
        call("auth", "revoke", "--user", "robot:" + name)
    else:
        name = "pam-agent-publisher-" + secrets.token_hex(8)
    robot = "robot:" + name
    for subject in (OPERATOR, robot):
        call("auth", "set", "project", PROJECT, "projectViewer", subject)
        for repo in ("agent-inputs", "agent-reports", PIPELINE):
            writer = (subject, repo) in ((robot, "agent-reports"), (OPERATOR, "agent-inputs"))
            call("auth", "set", "repo", repo, "repoWriter" if writer else "repoReader", subject, *options)
    token = call("auth", "get-robot-token", name, "--ttl", "720h", "--quiet").decode().strip()
    _require(re.fullmatch("[0-9a-f]{32}", token) and
             pach_auth._read(cli, "auth", "whoami", token=token).startswith(f'You are "{robot}"\n'),
             "Unexpected native identity")
    cfg = dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=dict(
        pachd_address="grpc://127.0.0.1:30650", cluster_deployment_id=deployment, project=PROJECT,
        session_token=token))))
    obj = dict(apiVersion="v1", kind="Secret", immutable=True,
               metadata=dict(name="pam-agents-native", labels={"pam":"local-agents"}),
               data={"config": b64encode(_encode(cfg)).decode(),
                     "spec": b64encode(pipeline["spec_commit"]["id"].encode("ascii")).decode()})
    cluster.call("create", "-f", "-", "-o", "name", data=_encode(obj))
    print("Prepared pam-agents, agent-inputs, agent-reports and agent-review v1.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--resume", action="store_true", help="Recover an interrupted fresh install before Secret creation")
    args = parser.parse_args()
    os.umask(0o077)
    install(args.runtime.resolve(strict=True), args.resume)
