"""Project one approved MCP tool call into a disposable OpenShell VM."""
from hashlib import sha256
from pathlib import Path
import re

from . import live_shell
from .chat_bridge import _IMAGE


AGENTS = {
    "record": "Store the exact public message, such as a decision, external tool result or final answer.",
    "profile": "Describe row types and fields in JSON arrays or count words and lines in text.",
    "statistics": "Calculate count, min, max, mean and median for numbers, numeric record fields or numbers in text.",
    "quality": "Check for missing values and fields, duplicate rows, mixed records and malformed JSON arrays or objects.",
    "report": "Combine named upstream results into a compact Markdown report with a section per input.",
}
_SOURCE = Path(__file__).with_name("mcp_guest.py").read_text(encoding="utf-8")


class AgentError(RuntimeError):
    """A fixed message suitable for the model. Keep broker diagnostics private."""


def _text(value, max_bytes):
    return (type(value) is str and 0 < len(value) <= max_bytes and bool(value.strip())
            and not re.search(r"[\x00\ud800-\udfff]", value) and len(value.encode()) <= max_bytes)


def _receipt(receipt, attempt_id, source, payload):
    request = live_shell._encode(dict(source=source, payload=payload))
    if (type(receipt) is not dict or receipt.get("version") != live_shell.VERSION
            or receipt.get("deleted") is not True or receipt.get("driver") != "vm" or receipt.get("image") != _IMAGE
            or not live_shell._valid_id(receipt.get("sandbox_id"))
            or type(receipt.get("revision")) is not int or receipt.get("revision") <= 0
            or receipt.get("policy_sha256") != sha256(live_shell._encode(live_shell._POLICY)).hexdigest()
            or receipt.get("step_sha256") != sha256(request).hexdigest()):
        raise AgentError("Invalid OpenShell receipt. Inspect the original attempt before retrying.")
    fields = ("driver", "version", "sandbox_id", "deleted", "image", "revision", "policy_sha256", "step_sha256")
    return dict(attempt_id=attempt_id, **{k: receipt[k] for k in fields})


def _result(receipt, attempt_id, payload, source=_SOURCE, max_bytes=3072):
    sandbox = _receipt(receipt, attempt_id, source, payload)
    try:
        reply = receipt["result"]
        if (reply.keys() != {"jsonrpc", "id", "result"} or reply["jsonrpc"] != "2.0"
                or reply["id"] != attempt_id or reply["result"].keys() != {"isError", "content"}):
            raise ValueError
        if reply["result"]["isError"] is True:
            raise AgentError("Invalid or oversized data. Check the JSON or reduce the input.")
        content, = reply["result"]["content"]
        record = payload["params"]["name"] == "record"
        if (reply["result"]["isError"] is not False or content.keys() != {"type", "text"}
                or content["type"] != "text" or not _text(content["text"], 16000 if record else max_bytes)
                or record and content["text"] != payload["params"]["arguments"]["message"]):
            raise ValueError
        return dict(text=content["text"], sandbox=sandbox)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise AgentError("Invalid OpenShell result. Inspect the original attempt before retrying.") from None


def _validate(attempt_id, agent, message, inputs, agents):
    if (type(attempt_id) is not str or not re.fullmatch("[0-9a-f]{32}", attempt_id)
            or type(agent) is not str or agent not in agents or not _text(message, 16000) or len(message) > 4000
            or type(inputs) is not dict or len(inputs) > 4
            or any(type(k) is not str or not re.fullmatch("[a-z][a-z0-9-]{0,23}", k)
                   or not _text(v, 16000) or len(v) > 4000 for k, v in inputs.items())):
        raise AgentError("Use a catalog agent, a short message and at most four bounded parent outputs.")


def invoke(root: Path, attempt_id: str, agent: str, message: str, inputs: dict[str, str]) -> dict:
    """Use only the fixed guest as source. Parent outputs and the message travel as JSON data."""
    _validate(attempt_id, agent, message, inputs, AGENTS)
    if agent == "record":
        inputs = {}
    params = dict(name=agent, arguments=dict(message=message if not inputs else "", inputs=inputs))
    payload = dict(jsonrpc="2.0", id=attempt_id, method="tools/call", params=params)
    if len(live_shell._encode(dict(source=_SOURCE, payload=payload))) > live_shell._LIMIT:
        raise AgentError("Reduce the combined parent outputs to fit one OpenShell request.")
    try:
        broker = live_shell.LiveOpenShell(cli=root / "os10/bin/openshell", home=root / "home",
                                          gateway="pam-vm", image=_IMAGE, driver="vm", attempt_id=attempt_id)
        receipt = broker.run(source=_SOURCE, payload=payload)
        return _result(receipt, attempt_id, payload)
    except (live_shell.LiveShellError, OSError):
        raise AgentError("OpenShell execution unconfirmed. Check the local VM gateway and attempt before retrying.") from None
