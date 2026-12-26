"""Bounded Manager v1 messages. Transport and verified identity belong to the host."""
from collections.abc import Callable
from hashlib import sha256
import json
from pathlib import Path
import re

from .host_adapter import HostAdapter, _request
from .models import parse_json
from .tree import TOOLS

_SPEC = parse_json((Path(__file__).resolve().parents[2] / "api/openapi.yaml").read_text(encoding="utf-8"))
_SCHEMAS = _SPEC["components"]["schemas"]
VERSION = _SCHEMAS["RunRequest"]["properties"]["version"]["const"]
_LIMIT = 1 << 20
Transport = Callable[[str, bytes], tuple[int, bytes]]


class ProtocolError(ValueError):
    """Invalid or uncorrelated message. An invalid reply proves no target outcome."""


class ManagerError(RuntimeError):
    """Only a validated code and opaque identifiers may cross the error boundary."""

    def __init__(self, status, reply):
        self.status, self.code = status, reply["code"]
        self.call_id, self.delivery_id = reply["call_id"], reply["delivery_id"]
        super().__init__(self.code)


def _require(valid):
    if not valid:
        raise ProtocolError("Invalid Manager v1 message")


def _schema(node):
    if "$ref" in node:
        return _SCHEMAS[node["$ref"].split("/")[-1]]
    return node


def _check(node, value):
    """Validate the generated subset only. Never accept a schema or reference from a peer."""
    node = _schema(node)
    if "oneOf" in node:
        # All v1 unions use the tool name as a unique discriminator.
        _require(type(value) is dict)
        choices = [_schema(item) for item in node["oneOf"]]
        matched = [s for s in choices if s["properties"]["name"]["const"] == value.get("name")]
        _require(len(matched) == 1)
        return _check(matched[0], value)
    kind = node["type"]
    if kind == "object":
        fields = node["properties"]
        _require(type(value) is dict and set(node["required"]) <= value.keys() <= fields.keys())
        for name, item in value.items():
            _check(fields[name], item)
    elif kind == "array":
        _require(type(value) is list and len(value) <= node["maxItems"])
        for item in value:
            _check(node["items"], item)
    elif kind == "integer":
        _require(type(value) is int and node.get("minimum", value) <= value <= node.get("maximum", value))
    elif kind == "string":
        _require(type(value) is str and node.get("minLength", 0) <= len(value) <= node.get("maxLength", _LIMIT))
        if "pattern" in node:
            _require(re.fullmatch(node["pattern"], value))
        _require(not re.search(r"[\ud800-\udfff]", value))
    else:
        raise RuntimeError("Unsupported generated schema")
    if "const" in node:
        _require(value == node["const"])
    if "enum" in node:
        _require(value in node["enum"])


def _load(raw):
    _require(type(raw) is bytes and 0 < len(raw) <= _LIMIT)
    try:
        return parse_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ProtocolError("Invalid Manager v1 JSON") from None


def _dump(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    _require(len(raw) <= _LIMIT)
    return raw


def _contract(path, status=None):
    _require(type(path) is str and path in _SPEC["paths"])
    operation = _SPEC["paths"][path]["post"]
    if status is None:
        body = operation["requestBody"]
    else:
        _require(type(status) is int and str(status) in operation["responses"])
        body = operation["responses"][str(status)]
    return _schema(body["content"]["application/json"]["schema"])


def decode_request(path: str, raw: bytes) -> dict:
    request = _load(raw)
    _check(_contract(path), request)
    if request["operation"] == "step":
        try:
            _request(request["data"]["call"], TOOLS)
        except ValueError:
            raise ProtocolError("Invalid Manager v1 step") from None
    return request


def read_event(run_id: str, raw: bytes) -> dict:
    """Read the versioned event or wrap an original store event for offline review."""
    row = _load(raw)
    if type(row) is dict and "version" not in row:
        row = dict(version=VERSION, run_id=run_id, event=row)
    _check(_SCHEMAS["Event"], row)
    _require(row["run_id"] == run_id)
    return row


def _match(request, reply):
    data, result = request["data"], reply["data"]
    operation = request["operation"]
    if operation != "run":
        _require(result["run_id"] == data["run_id"])
    if operation == "step":
        call, outcome = data["call"], result["outcome"]
        args, item = call["arguments"]["args"], outcome["result"]
        _require(outcome["name"] == call["name"] and result["checkpoint"] == data["checkpoint"] + 1)
        if call["name"] in ("inspect_agent", "wait_agent", "cancel_agent"):
            _require(item["id"] == args["id"])
        elif call["name"] == "pfs_get":
            _require(item["id"] == args["commit"] and sha256(item["content"].encode()).hexdigest() == item["digest"])
        elif call["name"] == "pps_inspect":
            _require(item["id"] == args["job"])
    elif operation == "artifact":
        _require(result["artifact"]["id"] == data["commit"])
    elif operation == "export":
        _require((result["completeness"] == "complete") == (not result["gaps"]))


def decode_response(path: str, sent: bytes, status: int, raw: bytes) -> dict:
    _require(type(status) is int)
    request, reply = decode_request(path, sent), _load(raw)
    _check(_contract(path, status), reply)
    _require(all(reply[k] == request[k] for k in ("call_id", "operation", "version"))
             and reply["call_id"] != reply["delivery_id"])
    if status != 200:
        raise ManagerError(status, reply)
    _match(request, reply)
    return reply


class BaseClient:
    """Exactly one explicit transport call. Never retry or follow a redirect here."""

    def __init__(self, transport: Transport):
        self._transport = transport

    def _send(self, path, call_id, data):
        operation = _SPEC["paths"][path]["post"]["operationId"]
        request = dict(version=VERSION, operation=operation, call_id=call_id, data=data)
        _check(_contract(path), request)
        raw = _dump(request)
        decode_request(path, raw)
        received = self._transport(path, raw)
        _require(type(received) is tuple and len(received) == 2)
        status, reply = received
        return decode_response(path, raw, status, reply)


def host_step(adapter: HostAdapter, raw: bytes, *, delivery_id: str) -> bytes:
    """Bind a host-assigned delivery to an existing, authenticated simulation adapter."""
    path = "/manager/v1/step"
    request = decode_request(path, raw)
    data, call_id = request["data"], request["call_id"]
    _check(_contract(path, 200)["properties"]["delivery_id"], delivery_id)
    _require(delivery_id != call_id)
    if data["run_id"] != adapter.run_id:
        raise PermissionError("host_denied")
    receipt = adapter.call_tool(data["call"], version=data["version"], checkpoint=data["checkpoint"],
                                call_id=call_id)
    _require(receipt["version"] == data["version"] and receipt["call_id"] == call_id)
    outcome = dict(name=data["call"]["name"], result=receipt["result"])
    response = dict(version=VERSION, call_id=call_id, delivery_id=delivery_id, operation="step",
                    data=dict(run_id=adapter.run_id, checkpoint=receipt["checkpoint"], outcome=outcome))
    _check(_contract(path, 200), response)
    _match(request, response)
    return _dump(response)
