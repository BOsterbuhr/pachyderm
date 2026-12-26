"""Activate native auth once on an idle, disposable Docker Desktop pilot.

Keep the loopback forward and cluster under exclusive operator control. On any
interruption preserve native/ and inspect the installation before proceeding.
This command never retries activation, resets credentials or configures OIDC.
"""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

from . import pach_auth as auth
from .dispatch_pach import SCOPE
from .local_login import _config
from .native_pilot import _private
from .pach_auth import Blocked, _require


_PACHD = "docker.io/pachyderm/pachd:2.12.2"
_PROJECT = re.compile(r"pam-(?:live-0[123]|proof02|d-[a-f0-9]{10})")
_DEFAULTS = {("cluster",): "projectCreator", ("project", "default"): "projectWriter"}


def _runtime(path):
    _require(path.name == ".runtime" and not path.is_symlink(), "unsafe_runtime")
    root = path.resolve(strict=True)
    for directory in (root, root / "bin", root / "kube"):
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.geteuid()
                 and stat.S_IMODE(meta.st_mode) == 0o700, "unsafe_runtime")
    _require(not os.path.lexists(root / "native"), "native_already_exists")
    for name in ("bin/kubectl", "bin/pachctl", "kube/config"):
        meta = (root / name).lstat()
        _require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid() and meta.st_nlink == 1
                 and stat.S_IMODE(meta.st_mode) == (0o600 if name == "kube/config" else 0o700),
                 "unsafe_runtime_file")
    return root


def _deployment(root):
    def kube(*args):
        with tempfile.TemporaryDirectory(prefix="pam-kube-") as home:
            result = subprocess.run([str(root / "bin/kubectl"), "--kubeconfig", str(root / "kube/config"),
                                     "--context", "docker-desktop", "-n", SCOPE, *args],
                                    env={"HOME": home}, cwd=home, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=15)
        _require(result.returncode == 0, "pilot_check_failed")
        return result.stdout

    view = auth._object(kube("config", "view", "--minify", "-o", "json"))
    cluster, = view["clusters"]
    target = cluster["cluster"]
    # Docker Desktop with the kind provisioner publishes a dynamic loopback port.
    loopback = re.fullmatch(r"https://127\.0\.0\.1:([1-9][0-9]{3,4})", target["server"])
    _require(view["current-context"] == cluster["name"] == "docker-desktop"
             and (target["server"] == "https://kubernetes.docker.internal:6443"
                  or (loopback and 1024 <= int(loopback[1]) <= 65535))
             and target.get("certificate-authority-data") and not target.get("tls-server-name")
             and not target.get("proxy-url") and not target.get("insecure-skip-tls-verify"),
             "unexpected_kubernetes_target")
    deployment = auth._object(kube("get", "deployment/pachd", "-o", "json"))
    meta = deployment["metadata"]
    annotations = meta["annotations"]
    pod = deployment["spec"]["template"]["spec"]
    container, = pod["containers"]
    env = auth._unique([(e["name"], e.get("value")) for e in container["env"]])
    _require(meta["name"] == "pachd" and meta["namespace"] == SCOPE
             and annotations["meta.helm.sh/release-name"] == SCOPE
             and annotations["meta.helm.sh/release-namespace"] == SCOPE
             and deployment["spec"]["replicas"] == deployment["status"]["readyReplicas"] == 1
             and pod["nodeSelector"] == {"kubernetes.io/hostname": "desktop-worker"}
             and container["name"] == "pachd" and container["image"] == _PACHD
             and env["WORKER_IMAGE"] == "docker.io/pachyderm/worker:2.12.2"
             and env["WORKER_SIDECAR_IMAGE"] == _PACHD and env["STORAGE_BACKEND"] == "LOCAL"
             and env["STORAGE_HOST_PATH"] == f"/var/{SCOPE}/pachd"
             and not {"ACTIVATE_AUTH", "AUTH_ROOT_TOKEN", "ENTERPRISE_MEMBER"}.intersection(env),
             "unexpected_release")
    # The chart stores this non-credential identifier in a dedicated Secret.
    # Select only that key. Never request a raw Secret or print the identifier.
    encoded = kube("get", "secret/pachyderm-deployment-id-secret",
                   "-o", "jsonpath={.data.CLUSTER_DEPLOYMENT_ID}")
    deployment_id = base64.b64decode(encoded, validate=True).decode("ascii")
    _require(re.fullmatch(r"[A-Za-z0-9]{32}", deployment_id), "invalid_deployment")
    return deployment_id


def _objects(raw):
    # pachctl --raw emits adjacent proto JSON objects, including zero for empty lists.
    decoder = json.JSONDecoder(object_pairs_hook=auth._unique)
    raw = raw.strip()
    while raw:
        obj, end = decoder.raw_decode(raw)
        _require(isinstance(obj, dict), "invalid_inventory")
        yield obj
        raw = raw[end:].lstrip()


def _idle(cli):
    projects = set()
    for info in _objects(auth._read(cli, "list", "project", "--raw")):
        name = info["project"]["name"]
        _require(name not in projects and (name == "default" or _PROJECT.fullmatch(name)),
                 "unexpected_project")
        projects.add(name)
    _require("default" in projects, "missing_default_project")
    projects.remove("default")
    for info in _objects(auth._read(cli, "list", "repo", "--all-projects", "--raw")):
        repo = info["repo"]
        _require(repo["project"]["name"] in projects and repo["type"] == "user"
                 and re.fullmatch(r"tasks|review-notes|evidence-a(?:[1-9]|10)", repo["name"]),
                 "unexpected_repo")
    for info in _objects(auth._read(cli, "list", "pipeline", "--all-projects", "--raw")):
        pipeline = info["pipeline"]
        _require(pipeline["project"]["name"] in projects and pipeline["name"] == "review-notes"
                 and info["stopped"] is True and info["state"] == "PIPELINE_PAUSED",
                 "unexpected_or_running_pipeline")
    for info in _objects(auth._read(cli, "list", "job", "--all-projects", "--expand",
                                    "--history", "all", "--raw")):
        pipeline = info["job"]["pipeline"]
        _require(pipeline["project"]["name"] in projects and pipeline["name"] == "review-notes"
                 and info["state"] in ("JOB_SUCCESS", "JOB_FAILURE", "JOB_KILLED"), "unsettled_job")


def _inspect(cli, deployment):
    info = auth._object(auth._read(cli, "inspect", "cluster", "--raw"))
    _require(info["deployment_id"] == deployment and re.fullmatch(r"[a-f0-9]{32}", info["id"])
             and info.get("paused", False) is False and info.get("pending_restart", False) is False,
             "cluster_mismatch")
    return dict(id=info["id"], deployment_id=deployment, namespace=SCOPE)


def _inactive(cli):
    try:
        auth._read(cli, "auth", "whoami")
    except Blocked as exc:
        if str(exc) == "auth_inactive":
            return
        raise
    raise Blocked("auth_already_active")


def _write(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(fd)


def _persist(native, pin, token):
    # mkdir is also the one-shot lock. Retain the recovery state on any error.
    native.mkdir(mode=0o700)
    _write(native / "cluster.json", pin)
    _write(native / "admin.json", _config(pin["deployment_id"], token))
    for directory in (native, native.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _require(_private(native / "cluster.json") == pin
             and _private(native / "admin.json") == _config(pin["deployment_id"], token),
             "recovery_state_unverified")


def _activate(cli, deployment, token):
    # v2.12.2 ActivateCmd prints the token AND writes it to PACH_CONFIG.
    # Discard both streams and let it modify only a disposable anonymous config.
    with tempfile.TemporaryDirectory(prefix="pam-activate-") as home:
        config = Path(home) / "config"
        _write(config, _config(deployment))
        result = subprocess.run([str(cli), "--no-color", "auth", "activate", "--only-activate",
                                 "--supply-root-token"], cwd=home, umask=0o077, timeout=90,
                                env={"HOME": home, "PACH_CONFIG": str(config), "TMPDIR": home},
                                input=(token + "\n").encode("ascii"), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        _require(result.returncode == 0, "activation_unconfirmed")


def _bindings(cli, token, *, initial):
    # Check both complete bindings before removing either broad default.
    for resource, role in _DEFAULTS.items():
        expected = (["pach:root: [clusterAdmin]", "internal:auth-server: [clusterAdmin]"]
                    if resource == ("cluster",) else [])
        if initial:
            expected.append(f"allClusterUsers: [{role}]")
        actual = auth._read(cli, "auth", "get", *resource, token=token)
        _require(sorted(actual.splitlines()) == sorted(expected), "unexpected_default_grants")


def activate(runtime):
    root = _runtime(Path(runtime))
    cli = root / "bin/pachctl"
    deployment = _deployment(root)
    versions = list(_objects(auth._read(cli, "version", "--raw", "--timeout", "5s")))
    _require(len(versions) == 2, "version_mismatch")
    for version in versions:
        _require(version.get("additional", "") == ""
                 and [version[k] for k in ("major", "minor", "micro")] == [2, 12, 2],
                 "version_mismatch")
    _inactive(cli)
    pin = _inspect(cli, deployment)
    _idle(cli)
    _require(_inspect(cli, deployment) == pin, "cluster_changed")
    _inactive(cli)
    token = secrets.token_hex(16)
    _persist(root / "native", pin, token)
    _activate(cli, deployment, token)
    auth._read(cli, "auth", "whoami")  # Must now reject anonymous access.
    _require(_inspect(cli, deployment) == pin, "cluster_changed")
    _require(auth._read(cli, "auth", "whoami", token=token) == 'You are "pach:root"\n',
             "operator_not_verified")
    _bindings(cli, token, initial=True)
    for resource in _DEFAULTS:
        auth._read(cli, "auth", "set", *resource, "none", "allClusterUsers", token=token)
    _bindings(cli, token, initial=False)


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--activate", required=True, action="store_true")
    args = parser.parse_args(argv)
    try:
        activate(args.runtime)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            subprocess.SubprocessError):
        print("Native setup blocked. Preserve native/ and inspect the pilot before proceeding.")
        return 1
    print("Native authentication activated. Anonymous rejection and default grant removal verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
