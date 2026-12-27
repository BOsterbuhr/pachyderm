"""One bounded inference at an operator-selected HTTPS endpoint, outside the guest."""
from concurrent.futures import Future
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import socket
import ssl
from threading import Thread
import time
from urllib.parse import urlsplit

from .chat_adapter import decode
from .mcp_agents import AgentError, _text

_FAILURE = "Model request failed. Check the configured endpoint, limits and credentials."


def _settings():
    endpoint = os.environ["PAM_MODEL_ENDPOINT"]
    url = urlsplit(endpoint)
    model = os.environ["PAM_MODEL_NAME"]
    if (not endpoint.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in endpoint)
            or url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or not url.path.endswith("/chat/completions")
            or "\\" in endpoint or url.port == 0 or not _text(model, 256)):
        raise ValueError("Invalid model endpoint or model name.")
    token = None
    if key_file := os.environ.get("PAM_MODEL_API_KEY_FILE"):
        token = Path(key_file).read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[!-~]{1,4096}", token):
            raise ValueError("Invalid model credential file.")
    ctx = ssl.create_default_context(cafile=os.environ.get("PAM_MODEL_CA_FILE") or None)
    return model, token, url, ctx


def configured():
    if not os.environ.get("PAM_MODEL_ENDPOINT"):
        return False
    _settings()
    return True


def _post(conn, path, token, payload):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn.request("POST", path, json.dumps(payload, allow_nan=False).encode(), headers)
    with conn.getresponse() as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError
        return decode(raw)


def complete(messages, budget, check):
    """The endpoint, credential and token budget are never chosen by model output."""
    check()
    try:
        model, token, url, ctx = _settings()
        data = dict(model=model, messages=messages, max_tokens=budget, stream=False)
        conn = HTTPSConnection(url.hostname, url.port or 443, context=ctx, timeout=180)
        future = Future()

        def request():
            try:
                future.set_result(_post(conn, url.path, token, data))
            except Exception:
                future.set_exception(AgentError(_FAILURE))
            finally:
                conn.close()

        # Bound both a stalled connection and a response that trickles bytes.
        deadline = time.monotonic() + 190
        Thread(target=request, daemon=True).start()
        try:
            while True:
                check()
                if time.monotonic() >= deadline:
                    raise AgentError("Model request timed out.")
                try:
                    reply = future.result(timeout=1)
                    break
                except TimeoutError:
                    pass
        finally:
            if not future.done() and conn.sock is not None:
                try:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        check()
        choice, = reply["choices"]
        if choice["finish_reason"] == "length":
            raise AgentError("Model exhausted the agent token budget. Narrow the task or increase the budget.")
        text = choice["message"]["content"]
        usage = reply["usage"]
        prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
        if (choice["finish_reason"] != "stop" or choice["message"]["role"] != "assistant"
                or choice["message"].get("tool_calls") or choice["message"].get("function_call")
                or not _text(text, 16000) or len(text) > 4000 or token and token in text
                or type(prompt) is not int or not 0 <= prompt <= 8192
                or type(completion) is not int or not 0 <= completion <= budget):
            raise ValueError
        return dict(model=model, text=text, input_tokens=prompt, output_tokens=completion)
    except (AttributeError, KeyError, TypeError, ValueError, HTTPException, OSError):
        raise AgentError(_FAILURE) from None
