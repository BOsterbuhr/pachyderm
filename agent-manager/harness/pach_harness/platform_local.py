"""Keep the local pilot's loopback forward, VM gateway and worker outside the CLI session."""
import fcntl
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from .platform_link import link

BASE = Path(__file__).resolve().parents[2]
ROOT = BASE / ".runtime"
SERVICES = ROOT / "services"
URL = "http://localhost:4000/manager/"
PILOT = "pam-e237-pilot"
KUBE = [str(ROOT / "bin/kubectl"), "--kubeconfig", str(ROOT / "kube/config"),
        "--context", "docker-desktop", "-n", PILOT]
PYTHON = [sys.executable, "-E", "-B", "-S", "-m", "pach_harness"]
COMMANDS = {
    "console": [*KUBE, "port-forward", "--address=localhost", "service/pachyderm-proxy", "4000:8080"],
    "gateway": ["/bin/sh", str(BASE / "ops/start-vm.sh"), str(ROOT)],
    "worker": [*PYTHON, "worker"],
}


def listening(port):
    try:
        with socket.create_connection(("localhost", port), timeout=1):
            return True
    except OSError:
        return False


def console_ready():
    conn = HTTPConnection("localhost", 4000, timeout=3)
    try:
        conn.request("GET", "/manager/")
        response = conn.getresponse()
        return response.status == 200 and b"<title>Agent Manager" in response.read(4096)
    except (OSError, HTTPException):
        return False
    finally:
        conn.close()


def state():
    with link(ROOT, "manager") as request:
        return request("/api", {"action": "state", "args": {}})


def verify_pilot():
    result = subprocess.run([*KUBE, "--request-timeout=6s", "get", "deployment/pachd", "-o", "json"],
                            capture_output=True, check=True, timeout=10)
    data = json.loads(result.stdout)
    if (data["metadata"]["annotations"]["meta.helm.sh/release-name"] != PILOT
            or data["metadata"]["namespace"] != PILOT or data["status"].get("readyReplicas") != 1):
        raise RuntimeError("Expected a ready Docker Desktop pilot.")
    if listening(4000) and not console_ready():
        raise RuntimeError("Port 4000 is occupied or Console is unavailable. No process was replaced.")


def acquire():
    lock = (SERVICES / "local.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def running():
    lock = acquire()
    if lock is None:
        return True
    lock.close()
    return False


def spawn(command, name):
    with (SERVICES / (name + ".log")).open("wb") as log:
        return subprocess.Popen(command, cwd=BASE / "harness", stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, close_fds=True, start_new_session=True)


def stop_children(children):
    for name, child in reversed(list(children.items())):
        if child.poll() is None:
            # Let the worker close its private kubectl tunnel before exiting.
            child.send_signal(signal.SIGINT if name == "worker" else signal.SIGTERM)
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def supervise():
    lock = acquire()
    if lock is None:
        return
    children = {}
    stop = SERVICES / "stop"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while not stop.exists():
            for name, command in COMMANDS.items():
                if name in children and children[name].poll() is None:
                    continue
                if ((name == "console" and listening(4000))
                        or (name == "gateway" and listening(17671))):
                    continue
                if name == "worker":
                    # An existing worker may be serving this pilot from another session.
                    try:
                        if state()["broker"]["online"]:
                            continue
                    except OSError:
                        continue
                children[name] = spawn(command, name)
            for _ in range(10):
                if stop.exists():
                    break
                time.sleep(0.5)
    finally:
        stop_children(children)
        stop.unlink(missing_ok=True)
        lock.close()


def status():
    try:
        online = state()["broker"]["online"]
    except OSError:
        online = False
    console = console_ready()
    return dict(supervisor=running(), console=console, gateway=listening(17671), worker=online)


def serve(operation):
    os.umask(0o077)
    os.environ["KUBECONFIG"] = str(ROOT / "kube/config")
    os.environ["PATH"] = f"{ROOT}/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    os.environ.pop("PAM_MANAGER_PORT", None)
    try:
        if not ROOT.is_dir() or ROOT.is_symlink() or ROOT.stat().st_mode & 0o077:
            raise RuntimeError("Expected a prepared private pilot runtime.")
        SERVICES.mkdir(mode=0o700, exist_ok=True)
        if SERVICES.is_symlink() or SERVICES.stat().st_mode & 0o077:
            raise RuntimeError("Expected a private services directory.")
        if operation == "_serve":
            supervise()
            return 0
        if operation == "stop":
            if running():
                if any(r["status"] not in {"completed", "failed", "interrupted", "cancelled"}
                       for r in state()["runs"]):
                    raise RuntimeError("Finish or cancel active runs before stopping local services.")
                (SERVICES / "stop").touch()
                for _ in range(70):
                    if not running():
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError("Shutdown pending. Check local status.")
            print("Local supervisor stopped. Cluster and independently started services left unchanged.")
            return 0
        ready_after = 0
        if operation == "start":
            verify_pilot()
            if not running():
                # A just-stopped worker remains online for the manager's 15-second
                # heartbeat window. Do not return success based on that old lease.
                if state()["broker"]["online"]:
                    ready_after = time.monotonic() + 16
                (SERVICES / "stop").unlink(missing_ok=True)
                spawn([*PYTHON, "local", "_serve"], "supervisor")
        for _ in range(25 if operation == "start" else 1):
            current = status()
            if all(current.values()) and time.monotonic() >= ready_after:
                break
            if operation == "start":
                time.sleep(1)
        print(" • ".join(f"{key} {'online' if ok else 'offline'}" for key, ok in current.items()))
        if current["console"]:
            print(URL)
        return 0 if all(current.values()) else 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        print("Check the prepared Docker Desktop pilot and .runtime/services logs.", file=sys.stderr)
    return 2
