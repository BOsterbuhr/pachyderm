"""Run the committed manager database and mTLS checks on isolated Docker Desktop."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'harness'))
from pach_harness.postgres_config import driver_payload, _INSTALL, _WHEELS
from pach_harness.dispatch_pach import PYTHON_IMAGE

PG = "pachyderm/postgresql@sha256:1070cba5e0e7c752f0b6de6eedcc151f0b3106e0d8ab92053340c459c028a7f5"
DOCKER = ["docker", "--context", "desktop-linux"]
SETUP = "set -eu; umask 077; mkdir /tmp/check; cd /tmp/check; tar xf -; "


def run(runtime):
    # Build the image inputs from committed code only. Never mount an operator home.
    wheels = driver_payload(runtime)
    source = subprocess.check_output(["git", "archive", "HEAD", "core/migrations", "core/tests",
                                      "harness/pach_harness", "harness/tests"], cwd=ROOT)
    stream = BytesIO(source)
    with tarfile.open(fileobj=stream, mode="a") as archive:
        for file, data in (("driver.bin", wheels), ("install.py", _INSTALL.encode())):
            member = tarfile.TarInfo(file)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))
    name = "pam-b06-" + secrets.token_hex(12)
    subprocess.run([*DOCKER, "volume", "create", "--driver", "local", "--opt", "type=tmpfs",
                    "--opt", "device=tmpfs", "--opt", "o=uid=1000,gid=1000,mode=0700,size=8m", name],
                   check=True, stdout=subprocess.DEVNULL)

    def launch(image, command, payload, *options):
        subprocess.run([*DOCKER, "run", "--rm", "-i", "--pull", "never", "--network", "none",
                        "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
                        "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
                        "--mount", f"type=volume,src={name},dst=/tmp/pam-b06-share,volume-nocopy",
                        "--entrypoint", "/bin/sh", *options, image, "-c", SETUP + command],
                       input=payload, check=True, timeout=215)

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            db = workers.submit(launch, PG,
                                "export PATH=/usr/lib/postgresql/13/bin:$PATH; "
                                "PAM_TEST_SIDECAR=1 bash core/tests/manager-db.sh", source)
            client = workers.submit(launch, PYTHON_IMAGE,
                                    "python3 -IBS install.py " + " ".join(_WHEELS.values()) +
                                    " < driver.bin; PYTHONPATH=/driver python3 -BS core/tests/postgres_store.py",
                                    stream.getvalue(), "--tmpfs", "/driver:rw,exec,uid=1000,gid=1000,mode=0700")
            client.result()
            db.result()
    finally:
        subprocess.run([*DOCKER, "volume", "rm", name], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Supply the private runtime path for the pinned local driver wheels")
    run(Path(sys.argv[1]).resolve(strict=True))
