"""Credential-separated worker for OpenShell VMs or disposable Kubernetes Jobs."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
from threading import Lock
import time

from . import chat_llama, kube_sandbox, live_shell, mcp_agents, mcp_llm
from .chat import ChatError, _DEFAULT_DATA
from .chat_bridge import _IMAGE
from .platform_link import link

_MODEL = Lock()


def portable():
    driver = os.environ.get("PAM_SANDBOX_DRIVER", "vm")
    if os.environ.get("PAM_PORTABLE") == "true":
        if driver != "kubernetes":
            raise ValueError("Portable workers require Kubernetes sandbox configuration.")
        return True
    if driver != "vm":
        raise ValueError("Unexpected sandbox driver.")
    return False


def execute(root, task, check):
    args = root, task["attempt_id"], task["kind"], task["message"], task["inputs"]
    try:
        if portable():
            return kube_sandbox.invoke(task, check)
        if task["kind"] in mcp_llm.AGENTS:
            metrics = {}
            with _MODEL:
                check()
                reply = mcp_llm.invoke(*args, check, budget=task["budget"], instructions=task["instructions"],
                                       memory=task["memory"], metrics=metrics)
            return dict(reply, **metrics)
        check()
        return mcp_agents.invoke(*args)
    except mcp_agents.AgentError as exc:
        return dict(error=str(exc), text=str(exc))
    except Exception:
        message = "Worker interrupted. Check the original sandbox attempt."
        return dict(error=message, text=message)


def probe(root):
    if portable():
        return kube_sandbox.probe()
    gateway = live_shell.LiveOpenShell(cli=root / "os10/bin/openshell", home=root / "home",
                                       gateway="pam-vm", image=_IMAGE, driver="vm")
    gateway.probe()
    try:
        chat_llama._assets(root)
        return True
    except ChatError:
        return False


class Worker:
    def __init__(self, root):
        self.root = root
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.pending = {}
        self.channel = None

    def start(self, claim):
        task, lease = claim["task"], claim["lease"]
        key = task["attempt_id"]
        if key in self.pending:
            return
        identity = dict(attempt_id=key, lease=lease)
        last = 0

        def check():
            nonlocal last
            if time.monotonic() - last <= 3:
                return
            # Keep the same lease while the manager is being restarted.
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                channel = self.channel
                if channel is not None:
                    try:
                        if channel("/check", identity).get("active") is not True:
                            raise mcp_agents.AgentError("Worker lease cancelled.")
                        last = time.monotonic()
                        return
                    except OSError:
                        pass
                time.sleep(1)
            raise mcp_agents.AgentError("Worker lease could not be confirmed.")

        self.pending[key] = (identity, self.pool.submit(execute, self.root, task, check))

    def cycle(self, llama):
        for key, (identity, future) in list(self.pending.items()):
            if future.done():
                reply = self.channel("/complete", dict(identity, result=future.result()))
                if reply.get("error"):
                    self.channel("/abandon", identity)
                del self.pending[key]
        pending = {key: identity["lease"] for key, (identity, _) in self.pending.items()}
        claim = self.channel("/claim", dict(available=len(self.pending) < 2, llama=llama, pending=pending))
        if portable():
            if "error" in claim:
                raise OSError("Worker heartbeat rejected.")
            Path("/tmp/pam-worker-ready").touch(mode=0o600)
        if "task" in claim:
            self.start(claim)

    def run(self):
        while True:
            try:
                llama = probe(self.root)
                with link(self.root, "worker") as request:
                    self.channel = request
                    last = time.monotonic()
                    while True:
                        if time.monotonic() - last > 30:
                            llama = probe(self.root)
                            last = time.monotonic()
                        self.cycle(llama)
                        time.sleep(1)
            except (OSError, live_shell.LiveShellError):
                target = "Kubernetes sandbox policy" if portable() else "private OpenShell VM gateway"
                print(f"Waiting for Agent Manager and the {target}.", file=sys.stderr)
            finally:
                self.channel = None
            time.sleep(4)


def serve(args):
    root = Path(args.runtime).resolve() if args.runtime else _DEFAULT_DATA.parent
    try:
        Worker(root).run()
    except KeyboardInterrupt:
        return 0
