"""Private local pilot tunnel. Worker and model use distinct client credentials."""
from contextlib import contextmanager
from http.client import HTTPSConnection, HTTPException
import json
import os
import ssl

from .chat import ChatError, _forward


@contextmanager
def link(root, role):
    directory = root / "native" / "platform" / role
    ctx = ssl.create_default_context(cafile=str(directory / "ca.crt"))
    ctx.load_cert_chain(directory / "tls.crt", directory / "tls.key")

    def request(path, body):
        conn = HTTPSConnection("127.0.0.1", port, context=ctx, timeout=12)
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
