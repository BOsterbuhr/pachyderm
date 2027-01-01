"""Reconnect the prepared Mac pilot. No installation, credential rotation or cluster writes."""
import argparse
from contextlib import closing
import fcntl
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import os
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "harness"))
from pach_harness.chat_llama import MODEL, _assets

PILOT = "pam-e237-pilot"
HOST = "127.0.0.1"
FORWARDS = {"pachyderm-proxy": {4000: 8080}, "pachd": {30650: 30650, 30600: 30600, 30657: 30657},
            "pam-dex": {15556: 5556}}


def cluster(runtime):
    cmd = [str(runtime / "bin/kubectl"), "--kubeconfig", str(runtime / "kube/config"),
           "--context", "docker-desktop", "-n", PILOT]

    def value(args, field):
        return subprocess.check_output([*cmd, *args, "-o", "jsonpath=" + field], text=True,
                                       stderr=subprocess.DEVNULL, timeout=12)

    if (value(["config", "view", "--minify"], "{.contexts[0].name}") != "docker-desktop"
            or value(["get", "deployment/pachd"],
                     r"{.metadata.annotations.meta\.helm\.sh/release-name}") != PILOT
            or value(["get", "deployment/pam-manager"],
                     "{.spec.template.spec.serviceAccountName}") != "pam-m09-chat"):
        raise RuntimeError("Expected the existing Docker Desktop Model chat pilot.")
    return cmd


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(.5)
        return sock.connect_ex((HOST, port)) == 0


def healthy(conn, path, marker):
    try:
        with closing(conn):
            conn.request("GET", path)
            with conn.getresponse() as response:
                return response.status == 200 and marker in response.read(4096)
    except ssl.SSLError:
        raise RuntimeError("The local model TLS certificate did not verify.") from None
    except (HTTPException, OSError):
        return False


def resume(runtime):
    command = cluster(runtime)
    home = runtime / "services/m09"
    for path in (home, home / "server.crt", home / "server.key", home / "local.key"):
        info = path.lstat()
        kind = stat.S_ISDIR if path == home else stat.S_ISREG
        if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Use an owned, private Model chat runtime.")
    ctx = ssl.create_default_context(cafile=str(home / "server.crt"))
    children = []

    def start(args):
        children.append(subprocess.Popen(args, cwd=home, env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                                         start_new_session=True, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    with (home / "resume.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for service, ports in FORWARDS.items():
            missing = [f"{local}:{remote}" for local, remote in ports.items() if not listening(local)]
            if missing:
                start([*command, "port-forward", "--address=127.0.0.1,::1", "svc/" + service, *missing])
        if not listening(18443):
            binary, weights = _assets(runtime.parents[1])
            start([str(binary), "--model", str(weights), "--alias", MODEL, "--host", HOST, "--port", "18443",
                   "--api-key-file", "local.key", "--ssl-key-file", "server.key", "--ssl-cert-file", "server.crt",
                   "--offline", "--no-ui", "--no-slots", "--parallel", "1", "--ctx-size", "12288",
                   "--threads", "4", "--threads-batch", "4", "--batch-size", "512", "--ubatch-size", "128",
                   "--cache-ram", "128", "--device", "none", "--gpu-layers", "0", "--fit", "off",
                   "--load-mode", "none", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
                   "--flash-attn", "on", "--poll", "0", "--poll-batch", "0", "--temp", "0.1"])

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if any(p.poll() is not None for p in children):
                raise RuntimeError("A pilot process exited. Check the model installation and loopback ports.")
            if (all(listening(port) for ports in FORWARDS.values() for port in ports)
                    and healthy(HTTPConnection("localhost", 4000, timeout=3), "/manager/", b"<title>Agent Manager")
                    and healthy(HTTPSConnection(HOST, 18443, context=ctx, timeout=3), "/health", b'"ok"')):
                print("Model chat is ready at http://localhost:4000/manager/#chat")
                return
            time.sleep(.5)
        raise RuntimeError("Pilot readiness timed out. Check Docker Desktop, Console and model availability.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=BASE / ".runtime/pilot-m08/.runtime")
    os.umask(0o077)
    try:
        resume(parser.parse_args().runtime.expanduser().resolve())
    except (OSError, subprocess.SubprocessError, ValueError):
        sys.exit("Check the prepared runtime, model assets and running Docker Desktop pilot.")
    except RuntimeError as error:
        sys.exit(str(error))
