"""The operator side of the conversation bridge. No native credentials enter model context."""
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from .chat_pps import ChatPPS
from .chat_store import ChatError
from .models import parse_json


def _private(path):
    info = path.lstat()
    if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and info.st_nlink == 1):
        raise ChatError("Check ownership and permissions on the private chat profile.")
    return path.read_bytes()


class Sender:
    """One authenticated private socket, separate from the public Console routes."""
    def __init__(self, port, key):
        self.port = port
        self.key = key

    def backfill(self, metadata):
        self._send("/backfill", json.dumps(metadata).encode())

    def post(self, data=None):
        self._send("/check" if data is None else "/snapshot", data or b"")

    def poll(self, request):
        return self._send("/poll", json.dumps(request).encode())

    def _send(self, route, data):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)) as conn:
            conn.request("POST", route, data,
                         {"X-Pam-Ingress": self.key, "Content-Type": "application/json"})
            with conn.getresponse() as response:
                if route == "/poll":
                    if response.status != 200:
                        raise ChatError("Console command channel unavailable.")
                    raw = response.read(65537)
                    if len(raw) > 65536 or response.getheader("Content-Length") != str(len(raw)):
                        raise ChatError("Invalid Console response.")
                    return parse_json(raw.decode())
                if response.status != 204:
                    raise ChatError("Console did not accept the chat connection.")


@contextmanager
def native(root, pachd_port, ingress_port):
    key = _private(Path(root).resolve() / "native/chat/ingress").decode()
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ChatError("Unexpected chat ingress configuration.")
    with publisher(root, pachd_port) as (pipeline, deployment):
        sender = Sender(ingress_port, key)
        sender.post()
        yield pipeline, sender, deployment


@contextmanager
def publisher(root, pachd_port):
    """Authenticate the scoped PFS/PPS writer independently of the browser bridge."""
    root = Path(root).resolve()
    cli = root / "bin/pachctl"
    directory = root / "native/chat"
    config = json.loads(_private(directory / "config"))
    context = config["v2"]["contexts"]["pam"]
    pin = json.loads(_private(root / "native/cluster.json"))
    if not (config["v2"]["active_context"] == "pam" and context["project"] == "pam-chat"
            and pin["namespace"] == "pam-e237-pilot" and context["cluster_deployment_id"] == pin["deployment_id"]):
        raise ChatError("Unexpected pilot or chat project configuration.")
    with TemporaryDirectory() as temp:
        path = Path(temp) / "config"
        context["pachd_address"] = f"grpc://127.0.0.1:{pachd_port}"
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        try:
            def read(*args):
                return subprocess.check_output([str(cli), "--no-color", *args], cwd=temp, timeout=10,
                                               stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                               env={"PACH_CONFIG": str(path), "HOME": temp}).decode()
            info = json.loads(read("inspect", "cluster", "--raw"))
            if (not all(pin.get(k) and info.get(k) == pin[k] for k in ("id", "deployment_id"))
                    or not re.match(r'^You are "robot:pam-chat-writer-[0-9a-f]{16}"', read("auth", "whoami"))):
                raise ChatError("The chat publisher belongs to a different project or cluster.")
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ChatError("Could not verify the local chat publisher. Check pachd and the robot credential.") from None
        yield ChatPPS(cli, path), json.dumps([info["id"], info["deployment_id"]])
