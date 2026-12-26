"""Restore only the synthetic data plane into disposable memory with no network."""
import argparse
import io
import json
import os
from pathlib import Path
import stat
import re
import tempfile
import secrets
import subprocess
import tarfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capture import BASE, IMAGE, docker, members, require, sha

TREE = "5663dcbb9fec356d12ed88b4047b5bbfe81c26a73a46bff770ca2d5c238291ba"
SCRIPT = """
set -euo pipefail
umask 077
export PATH=/usr/lib/postgresql/13/bin:$PATH
mkdir /tmp/drill
cd /tmp/drill
tar -xf - --no-same-owner
chmod -R a-w objects
export PGHOST=/tmp/drill PGUSER=drill PGDATABASE=drill
initdb -U drill --auth-local=trust --auth-host=reject --locale=C -E UTF8 -D db >/dev/null
pg_ctl -D db -o "-k /tmp/drill -c listen_addresses= -c shared_buffers=16MB" -l server.log -w start >/dev/null
trap 'pg_ctl -D db -m fast -w stop >/dev/null' EXIT
createdb drill
pg_restore --no-owner --no-privileges --exit-on-error -d drill metadata.dump
psql -X -v ON_ERROR_STOP=1 -q <<'SQL'
CREATE ROLE observer LOGIN;
GRANT USAGE ON SCHEMA core,pfs,storage TO observer;
GRANT SELECT ON ALL TABLES IN SCHEMA core,pfs,storage TO observer;
ALTER ROLE observer SET default_transaction_read_only = on;
SQL
./reader
"""


def pins():
    raw = (BASE / "evidence/native-tree.json").read_bytes()
    require(sha(raw) == TREE, "wrong_fixture")
    tree = json.loads(raw)
    result = []
    for f in tree["artifacts"]:
        value = f["content"].encode()
        require(sha(value) == f["digest"], "bad_digest")
        row = dict(project=f["project"], repo=f["repo"], commit=f["commit"],
                   path=f["path"], size=len(value), digest=f["digest"])
        result.append(row)
        if row["repo"] == "review-notes":
            job, = (j for j in tree["jobs"] if j["output_commit"] == row["commit"])
            require(job["sha256"] == row["digest"], "bad_job")
            result.append(dict(row, repo="tasks", commit=job["input_commit"]))
    require(len(result) == len({(p["repo"], p["commit"]) for p in result}) == 9, "coverage")
    return result


def private(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and 0 < info.st_size <= limit, "unsafe_input")
        data = f.read(limit + 1)
        require(len(data) == info.st_size, "file_changed")
        return data


def inventory(directory, expected):
    raw = private(directory / "inventory.json", 4096)
    require(sha(raw) == expected, "wrong_inventory")
    db = private(directory / "metadata.dump", 64 << 20)
    tar = private(directory / "objects.tar", 64 << 20)
    inv = json.loads(raw)
    require(inv["database_sha256"] == sha(db) and inv["objects_sha256"] == sha(tar)
            and len(db) == inv["database_bytes"] and len(tar) == inv["object_bytes"]
            and inv["schema"] == 1, "mixed_backup")
    files = members(tar)
    require(len(files) == inv["chunk_files"], "wrong_count")
    return db, files


def isolated(payload, script):
    # A killed docker client can leave the container alive. Only clean up this
    # exact run, using a random label and the daemon-issued container ID.
    label = "pam.drill=" + secrets.token_hex(16)
    with tempfile.TemporaryDirectory() as home:
        cid = Path(home) / "id"
        try:
            return docker("run", "-i", "--rm", "--pull=never", "--network=none", "--read-only",
                          "--log-driver=none", "--cidfile", str(cid), "--label", label,
                          "--user=1000:0", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                          "--pids-limit=96", "--memory=512m",
                          "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=256m",
                          "--entrypoint", "/bin/bash", IMAGE, "-ec", script, data=payload, timeout=130)
        finally:
            def matching():
                return docker("ps", "-aq", "--no-trunc", "--filter", "label=" + label).decode().split()
            ids = matching()
            if ids:
                require(cid.is_file() and ids == [cid.read_text().strip()]
                        and re.fullmatch("[0-9a-f]{64}", ids[0]), "cleanup_unconfirmed")
                docker("rm", "--force", ids[0])
                require(not matching(), "cleanup_unconfirmed")


def trial(db, files, reader, expected):
    pack = io.BytesIO()
    with tarfile.open(fileobj=pack, mode="w") as archive:
        def add(name, data, mode=0o600):
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(data), mode
            archive.addfile(item, io.BytesIO(data))
        add("metadata.dump", db)
        add("pins.json", json.dumps(expected).encode())
        add("reader", reader, 0o700)
        for name, data in files.items():
            add("objects/" + name, data)
    if not files:
        script = SCRIPT.replace("chmod -R a-w objects", "mkdir -p objects/chunk")
    else:
        script = SCRIPT
    return isolated(pack.getvalue(), script)


def rehearse(directory, digest, binary):
    db, objects = inventory(directory, digest)
    reader = private(binary, 140 << 20)
    expected = pins()
    positive = trial(db, objects, reader, expected)
    require(positive.strip() == b"verified 3 reports, 3 inputs, 3 outputs", "unverified")
    # Run a second disposable database. Demand the storage reader's exact error.
    try:
        trial(db, {}, reader, expected)
    except subprocess.CalledProcessError as exc:
        require(exc.returncode == 1 and exc.stderr.strip().splitlines()[-1:] == [b"missing chunk"],
                "unverified_negative")
    else:
        raise RuntimeError("metadata alone unexpectedly passed")
    return dict(schema=1, scope="PFS logical restore, isolated PostgreSQL and local objects",
                deployment="2.12.2", postgres_image=IMAGE, source_tree_sha256=TREE,
                network="none", backend="local", reader="read-only", chunk_files=len(objects),
                original_commits=expected, missing_chunks_rejected=True, sessions_restored=False,
                staging_authorized=False, status="verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy", type=Path, required=True)
    parser.add_argument("--inventory-sha256", required=True)
    parser.add_argument("--reader", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(rehearse(args.copy, args.inventory_sha256, args.reader), indent=2, sort_keys=True))
