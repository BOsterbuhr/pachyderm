"""Private mTLS transport for Kubernetes and local clients. Worker and model use distinct client credentials."""
from contextlib import contextmanager
from http.client import HTTPSConnection, HTTPException
import json
import os
import re
import ssl

from .chat import ChatError, _forward


@contextmanager
def link(root, role):
    directory = root / "native" / "platform" / role
    ctx = ssl.create_default_context(cafile=str(directory / "ca.crt"))
    ctx.load_cert_chain(directory / "tls.crt", directory / "tls.key")

    host = "127.0.0.1"

    def request(path, body):
        # Each native probe issues one non-waiting pachctl command (20s timeout).
        live = path == "/api" and body.get("action") in (
            "target", "inspect_pipeline", "inspect_job", "inspect_commit", "get_file")
        conn = HTTPSConnection(host, port, context=ctx, timeout=24 if live else 12)
        try:
            conn.request("POST", path, json.dumps(body).encode(), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise OSError("Manager request rejected.")
            data = json.loads(response.read(16 << 20))
            if type(data) is not dict:
                raise OSError("Invalid manager response.")
            return data
        except (HTTPException, ValueError):
            raise OSError("Manager connection unavailable.") from None
        finally:
            conn.close()
    forwarded = os.environ.get("PAM_MANAGER_PORT")
    if os.environ.get("PAM_PORTABLE") == "true" and role == "worker":
        host = os.environ.get("PAM_MANAGER_HOST", "")
        if forwarded or not host or len(host) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", label) for label in host.split(".")):
            raise OSError("Expected the Manager Service DNS name.")
        port = 8082
        yield request
        return
    # Codex may start the stdio server with a clean environment. Keep the
    # loopback port next to the client certificate, never in a project file.
    port_file = directory / "port"
    if role == "manager" and not forwarded and port_file.is_file():
        forwarded = port_file.read_text(encoding="ascii").strip()
        if not forwarded:
            raise OSError("Expected a private loopback port.")
    if forwarded:
        if not forwarded.isascii() or not forwarded.isdigit() or len(forwarded) > 5 or not 1 <= int(forwarded) <= 65535:
            raise OSError("Use a valid private manager tunnel port.")
        port = int(forwarded)
        yield request
        return
    try:
        with _forward("service/pam-manager", 8082) as (_, port):
            yield request
    except ChatError:
        raise OSError("Check the Docker Desktop pilot and manager.") from None
