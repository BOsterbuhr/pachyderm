"""Trusted host interface to the local Manager v1 step listener."""
from http.client import HTTPSConnection
from pathlib import Path
import re
import ssl

from api.client import Call, Client, StepResponse
from .companion import _port
from .envelopes import ProtocolError, _LIMIT
from .host_adapter import VERSION


class StepTransport:
    """Use a new mTLS connection for each call. Never follow redirects or retry."""

    def __init__(self, endpoint: str, tls_dir: Path):
        self.port = _port(endpoint)
        if not tls_dir.is_absolute():
            raise ValueError("Expected an absolute TLS directory")
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_verify_locations(cafile=tls_dir / "ca.crt")
        self.context.load_cert_chain(tls_dir / "tls.crt", tls_dir / "tls.key")

    def __call__(self, path: str, raw: bytes) -> tuple[int, bytes]:
        if path != "/manager/v1/step" or type(raw) is not bytes or not 0 < len(raw) <= _LIMIT:
            raise ProtocolError("Expected Manager v1 step")
        client = HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=10)
        try:
            client.request("POST", path, body=raw, headers={"Content-Type": "application/json"})
            with client.getresponse() as reply:
                lengths = reply.headers.get_all("Content-Length", [])
                if (reply.headers.get_all("Content-Type") != ["application/json"]
                        or "Transfer-Encoding" in reply.headers or "Content-Encoding" in reply.headers
                        or len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,6}", lengths[0])
                        or int(lengths[0]) > _LIMIT):
                    raise ProtocolError("Invalid step response")
                response = reply.read(_LIMIT + 1)
                if len(response) != int(lengths[0]):
                    raise ProtocolError("Incomplete step response")
                return reply.status, response
        finally:
            client.close()


class ToolClient:
    """Bind the run and actor credential outside the proposed tool request."""

    def __init__(self, endpoint: str, tls_dir: Path, run_id: str):
        self._client = Client(StepTransport(endpoint, tls_dir))
        self._run_id = run_id

    def step(self, *, call_id: str, checkpoint: int, call: Call) -> StepResponse:
        return self._client.step(call_id=call_id, data=dict(
            run_id=self._run_id, checkpoint=checkpoint, version=VERSION, call=call))
