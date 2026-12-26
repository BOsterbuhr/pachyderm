"""Rehearse one isolated Dex key rotation. Run from the Agent Manager repository root."""
from contextlib import ExitStack
from io import BytesIO
import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path.cwd()
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "harness"))
from pach_harness import local_provider as provider

DEX = "ghcr.io/dexidp/dex@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab"
PYTHON = "python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
_ISSUE = "umask 077; tar -xf -; exec /usr/local/bin/dex serve /tmp/config.yaml"
_CHECK = """umask 077
tar -xf -
python3 -I -B -m pip --isolated --disable-pip-version-check --no-cache-dir install \
    --no-index --only-binary=:all: --no-deps --no-compile --target=/tmp/deps wheels/*.whl >/dev/null 2>&1 \
    || { echo wheel_install_failed; exit 1; }
exec python3 -B -S /tmp/verify.py
"""
_FAILURES = {b"wheel_install_failed", b"network", b"dependencies", b"discovery", b"login",
             b"new_key", b"wrong_key", b"retirement", b"expiry", b"renewal"}


def _require(condition):
    if not condition:
        raise ValueError("unverified")


def _archive(files):
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in files.items():
            _require(all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]*", p) for p in name.split("/")))
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.uid, info.gid = len(data), 0o600, 1001, 1001
            archive.addfile(info, BytesIO(data))
    return buffer.getvalue()


def _wheels(directory):
    _require(directory.is_absolute() and directory.is_dir())
    wanted = {}
    for row in (ROOT / "harness/requirements-identity.txt").read_text().splitlines():
        if row and not row.startswith("#"):
            name, version = row.split("==")
            wanted[name.split("[")[0].lower()] = version
    files = {}
    for path in directory.glob("*.whl"):
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 32 << 20)
        name, version, _ = path.name.split("-", 2)
        _require(wanted.pop(name.lower(), None) == version)
        files["wheels/" + path.name] = path.read_bytes()
    _require(not wanted and len(files) == 4)
    return files


def _sources():
    # Stream only package source loaded by the pinned probe, never a checkout or runtime directory.
    from pach_harness import issuer_probe

    _require(callable(issuer_probe._authorize))
    folder = (ROOT / "harness/pach_harness").resolve()
    files = {"verify.py": (HERE / "dex_rotation_probe.py").read_bytes()}
    for name, module in list(sys.modules.items()):
        if name == "pach_harness" or name.startswith("pach_harness."):
            path = Path(module.__file__).resolve()
            _require(path.parent == folder and path.suffix == ".py")
            files["pach_harness/" + path.name] = path.read_bytes()
    return files


def _profiles(directory):
    provider._prepare(directory)
    secret = next(provider._resources(directory))
    config = {k: base64.b64decode(data, validate=True) for k, data in secret["data"].items()}
    settings = json.loads(config["config.yaml"])
    settings["web"] = dict(https="127.0.0.1:15556", tlsCert="/tmp/tls.crt", tlsKey="/tmp/tls.key")
    settings["storage"]["config"]["file"] = "/tmp/dex.db"
    settings["expiry"] = dict(signingKeys="12s", idTokens="30s")
    config["config.yaml"] = json.dumps(settings).encode()
    profile = provider._private(directory / "reviewer.json")
    login = dict(profile=profile, secret=settings["staticClients"][0]["secret"])
    return config, {"ca.crt": config["tls.crt"], "login.json": json.dumps(login).encode()}


def _create(image, network, script):
    _require((image == DEX and network == "none" and script == _ISSUE)
             or (image == PYTHON and re.fullmatch("container:[0-9a-f]{64}", network) and script == _CHECK))
    return ["create", "--pull=never", "--network", network, "--interactive", "--read-only",
            "--user=1001:1001", "--security-opt=no-new-privileges", "--cap-drop=ALL", "--pids-limit=96",
            "--memory=384m", "--log-driver=none", "--workdir=/tmp", "--env=HOME=/tmp",
            "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=160m,mode=1777", "--entrypoint=/bin/sh",
            image, "-ec", script]


def _run(wheels):
    stage = "preparation"
    try:
        _require(provider.IMAGE == DEX)
        files = _wheels(wheels) | _sources()
        socket = Path.home() / ".docker/run/docker.sock"
        _require(stat.S_ISSOCK(socket.stat().st_mode))
        docker = shutil.which("docker")
        _require(docker)
        with tempfile.TemporaryDirectory(prefix="dex-roll-") as tmp, ExitStack() as cleanup:
            env = dict(HOME=tmp, DOCKER_HOST="unix://" + str(socket), PATH=os.environ["PATH"])

            def command(*args, data=b"", timeout=15):
                return subprocess.run([docker, *args], env=env, cwd=tmp, input=data, capture_output=True,
                                      check=True, timeout=timeout).stdout.strip()

            def create(image, network, script):
                cid = command(*_create(image, network, script)).decode("ascii")
                _require(re.fullmatch("[0-9a-f]{64}", cid))
                cleanup.callback(command, "rm", "-f", cid)
                return cid

            stage = "desktop"
            _require(command("info", "--format", "{{.OperatingSystem}}") == b"Docker Desktop")
            stage = "fresh_profiles"
            config, login = _profiles(Path(tmp) / "profiles")
            payload = _archive(files | login)
            stage = "issuer"
            dex = create(DEX, "none", _ISSUE)
            stream = cleanup.enter_context(tempfile.TemporaryFile(dir=tmp))
            stream.write(_archive(config))
            stream.seek(0)
            process = subprocess.Popen([docker, "start", "-ai", dex], env=env, cwd=tmp, stdin=stream,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cleanup.callback(_stop, process)
            until = time.monotonic() + 10
            while command("inspect", "-f", "{{.State.Running}}", dex) != b"true":
                _require(process.poll() is None and time.monotonic() < until)
                time.sleep(0.2)
            stage = "verifier"
            verifier = create(PYTHON, "container:" + dex, _CHECK)
            stage = "rotation"
            try:
                result = command("start", "-ai", verifier, data=payload, timeout=145)
            except subprocess.CalledProcessError as error:
                result = (error.stdout or b"").strip()
                if result in _FAILURES:
                    stage = result.decode("ascii")
                raise
            _require(result == b"rotation_verified" and process.poll() is None)
            stage = "cleanup"
    except (Exception, KeyboardInterrupt):
        return dict(status="blocked", stage=stage)
    return dict(schema=1, status="verified", issuer="isolated-dex", network="loopback-only",
                signing_seconds=12, token_seconds=30, signature="RS256", subject_stable=True,
                new_key_verified=True, wrong_key_denied=True, old_key_absent=True,
                retired_lookup_denied=True, expired_token_denied=True)


def _stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--wheels", type=Path, required=True)
    args = parser.parse_args()
    report = _run(args.wheels)
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    sys.exit(main())
