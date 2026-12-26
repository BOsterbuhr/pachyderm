"""Operator-only, quiesced logical PFS capture for the prepared synthetic pilot."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
from contextlib import contextmanager
import subprocess
import sys
import tarfile
import tempfile


BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "harness"))
from pach_harness import native_pilot, native_setup
from pach_harness.pach_auth import _require as require

NS = "pam-e237-pilot"
IMAGE = "pachyderm/postgresql@sha256:1070cba5e0e7c752f0b6de6eedcc151f0b3106e0d8ab92053340c459c028a7f5"
CHECK = """
BEGIN READ ONLY;
SELECT (NOT EXISTS (SELECT FROM pfs.commits WHERE finished_time IS NULL)
    AND NOT EXISTS (SELECT FROM storage.chunk_objects WHERE NOT uploaded)
    AND NOT EXISTS (SELECT FROM core.projects WHERE name !~ '^(default|pam-(proof0[12]|live-0[123]|(d|tree)-[0-9a-f]{10}))$')
    AND (SELECT COUNT(*) FROM core.projects WHERE name = 'pam-tree-59958b9891')=1
    AND (SELECT COUNT(*) FROM pg_tables WHERE schemaname='auth')=2
    AND to_regclass('auth.auth_tokens') IS NOT NULL
    AND to_regclass('auth.principals') IS NOT NULL
    AND NOT EXISTS (SELECT FROM information_schema.columns WHERE table_schema='auth'
        AND table_name='principals' AND column_name NOT IN ('first_seen','subject')));
ROLLBACK;
"""


def run(args, data=b"", timeout=75):
    return subprocess.run(args, input=data, capture_output=True, check=True, timeout=timeout).stdout


def docker(*args, data=b"", timeout=75):
    return run(["docker", "--host", "unix://" + str(Path.home() / ".docker/run/docker.sock"), *args],
               data=data, timeout=timeout)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def members(raw):
    seen = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for item in archive:
            if item.name == "chunk" and item.isdir():
                continue
            require(item.isreg() and not item.issparse() and item.name not in seen
                    and re.fullmatch(r"chunk/[a-f0-9]{64}\.[a-f0-9]{16}(?:\.attrs)?", item.name)
                    and 0 < item.size <= 64 * 1024 ** 2, "unexpected_chunk")
            seen[item.name] = archive.extractfile(item).read()
    require(seen and all((n[:-6] if n.endswith(".attrs") else n + ".attrs") in seen for n in seen),
            "incomplete_chunks")
    return seen


@contextmanager
def quiesce(kube, pod, resource):
    """Resume only our own confirmed scale operation, fencing concurrent updates."""
    uid = resource["metadata"]["uid"]
    expected = resource["metadata"]["generation"] + 1
    require(resource["spec"]["replicas"] == 1, "unexpected_replicas")
    try:
        kube("scale", "deployment/pachd", "--current-replicas=1", "--replicas=0",
             "--resource-version=" + resource["metadata"]["resourceVersion"])
    except BaseException:
        print("Scale outcome uncertain. Inspect pachd before taking further action.", file=sys.stderr)
        raise
    try:
        kube("wait", "--for=delete", "pod", "-l", "app=pachd", "--timeout=90s")
        yield
    finally:
        current = pod("deployment/pachd")
        meta = current["metadata"]
        require(meta["uid"] == uid and meta["generation"] == expected
                and current["spec"]["replicas"] == 0, "deployment_changed_check_manually")
        kube("scale", "deployment/pachd", "--current-replicas=0", "--replicas=1",
             "--resource-version=" + meta["resourceVersion"])
        kube("rollout", "status", "deployment/pachd", "--timeout=110s")
        print("Pilot pachd ready. Re-establish its loopback forward.")


def capture(root):
    def kube(*args, data=b""):
        return run([str(root / "bin/kubectl"), "--kubeconfig", str(root / "kube/config"),
                    "--context", "docker-desktop", "-n", NS, *args], data=data, timeout=135)

    def pod(name):
        return json.loads(kube("get", name, "-o", "json"))

    def sql_ready():
        reply = kube("exec", "-i", "postgres-0", "--", "sh", "-ec",
                     'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -qAt -v ON_ERROR_STOP=1 '
                     '-U pachyderm -d pachyderm', data=CHECK.encode())
        require(reply == b"t\n", "database_not_idle")

    def idle(stopped):
        require(not any(item["spec"]["replicas"] or item["status"]["replicas"]
                        for item in pod("rc")["items"]), "active_workers")
        allowed = {"etcd-0", "postgres-0", "pg-bouncer", "pam-dex"}
        if not stopped:
            allowed.add("pachd")
        pods = pod("pods")["items"]
        require(len(pods) == len(allowed)
                and all(sum(p["metadata"]["name"] == n or p["metadata"]["name"].startswith(n + "-")
                            for p in pods) == 1 for n in allowed), "unexpected_pods")
        require(pod("deployment/pachw")["spec"]["replicas"] == 0, "active_pachw")
        require(pod("pod/postgres-0")["status"]["containerStatuses"][0]["imageID"] ==
                "docker.io/" + IMAGE, "postgres_mismatch")
        sql_ready()

    _, deployment, _ = native_pilot._admin(root)
    require(native_setup._deployment(root) == deployment, "deployment_mismatch")
    labels = json.loads(docker("container", "inspect", "desktop-worker", "--format", "{{json .Config.Labels}}"))
    require(labels["io.x-k8s.kind.cluster"] == "desktop" and labels["io.x-k8s.kind.role"] == "worker",
            "wrong_node")
    resource = pod("deployment/pachd")
    spec = resource["spec"]["template"]["spec"]
    require([v["hostPath"]["path"] for v in spec["volumes"] if "hostPath" in v]
            == ["/var/pam-e237-pilot/pachd"], "wrong_mount")
    idle(False)
    directory = Path(tempfile.mkdtemp(prefix="pfs-copy-", dir=root))
    print("Private capture", directory.name, flush=True)
    with quiesce(kube, pod, resource):
        idle(True)
        database = kube("exec", "postgres-0", "--", "sh", "-ec",
                        'export PGPASSWORD="$POSTGRES_PASSWORD"; exec pg_dump -U pachyderm -d pachyderm '
                        '-Fc -O -x -n core -n storage -n pfs -n auth -T auth.auth_tokens '
                        '--exclude-table-data=core.cluster_metadata')
        require(database.startswith(b"PGDMP") and len(database) < 64 * 1024 ** 2, "invalid_dump")
        objects = docker("exec", "desktop-worker", "tar", "-cf", "-", "-C", "/var/pam-e237-pilot/pachd", "chunk")
        require(len(objects) <= 64 << 20, "oversized_copy")
        entries = members(objects)
        idle(True)
        require(pod("deployment/pachd")["spec"]["replicas"] == 0, "writer_resumed")
        inventory = dict(schema=1, database_sha256=sha(database), objects_sha256=sha(objects),
                         database_bytes=len(database), object_bytes=len(objects), chunk_files=len(entries))
        for name, data in (("metadata.dump", database), ("objects.tar", objects),
                           ("inventory.json", json.dumps(inventory, sort_keys=True).encode())):
            with (directory / name).open("xb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        print("Inventory SHA-256", sha((directory / "inventory.json").read_bytes()), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--quiesce-synthetic-pilot", action="store_true", required=True)
    options = parser.parse_args()
    os.umask(0o077)
    capture(options.runtime.resolve(strict=True))
