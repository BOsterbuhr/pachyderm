"""One owner-only, offline llama.cpp server per Mac chat session."""
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import subprocess
from tempfile import TemporaryDirectory
import time

from .chat_store import ChatError

MODEL = "llama-3.1-8b-instruct"
_HOST = "127.0.0.1"


def _assets(root):
    assets = root.absolute() / "models" / "llama-3.1-8b"
    binary, weights = assets / "bin" / "llama-server", assets / "model.gguf"
    try:
        for path in (assets.parent, assets, binary.parent, binary, weights):
            info = path.lstat()
            expected = stat.S_ISREG if path in (binary, weights) else stat.S_ISDIR
            if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ChatError("Check ownership and permissions of the private Llama installation.")
        if not os.access(binary, os.X_OK) or weights.stat().st_size != 4920738944:
            raise ChatError("The local Llama installation is incomplete.")
    except OSError:
        raise ChatError("Install Llama 3.1 8B with ops/prepare-chat-model.py. See ops/chat.md.") from None
    return binary, weights


def _ready(port, key):
    try:
        with closing(http.client.HTTPConnection(_HOST, port, timeout=2)) as conn:
            conn.request("GET", "/v1/models", headers={"Authorization": "Bearer " + key})
            with conn.getresponse() as response:
                if response.status == 503:
                    return False
                if response.status == 200:
                    data = json.loads(response.read(65536))
                    if [item["id"] for item in data["data"]] == [MODEL]:
                        return True
    except (OSError, http.client.HTTPException):
        return False
    except (KeyError, TypeError, ValueError):
        pass
    raise ChatError("The local server did not confirm the expected Llama model.")


@contextmanager
def local_server(root):
    binary, weights = _assets(root)
    with socket.socket() as sock:
        sock.bind((_HOST, 0))
        port = sock.getsockname()[1]
    with TemporaryDirectory(prefix="pam-llama-") as home:
        key = secrets.token_urlsafe(32)
        key_file = Path(home) / "session"
        key_file.write_text(key)
        cmd = [str(binary), "--model", str(weights), "--alias", MODEL, "--host", _HOST,
               "--port", str(port), "--api-key-file", str(key_file), "--offline", "--no-ui", "--no-slots",
               "--parallel", "1", "--ctx-size", "8192", "--threads", "3", "--threads-batch", "3",
               "--batch-size", "512", "--ubatch-size", "128", "--cache-ram", "128",
               "--device", "none", "--gpu-layers", "0", "--fit", "off", "--load-mode", "none",
               "--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "--flash-attn", "on",
               "--poll", "0", "--poll-batch", "0"]
        # Do not inherit model credentials, cluster profiles, server flags or the operator's home.
        process = subprocess.Popen(cmd, cwd=home, env={"HOME": home, "PATH": "/usr/bin:/bin"},
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and process.poll() is None:
                if _ready(port, key) and process.poll() is None:
                    yield process, f"http://{_HOST}:{port}/v1/chat/completions", key
                    return
                time.sleep(.25)
            raise ChatError("Could not load Llama 3.1 8B. Check the local installation and available memory.")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
