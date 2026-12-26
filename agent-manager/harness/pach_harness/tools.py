"""Explicitly registered, in-process tools. Only register trusted Python handlers."""

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Literal


ParameterType = Literal["string", "integer", "number", "boolean"]
Handler = Callable[[dict], dict]
MAX_JSON_BYTES = 16 * 1024
_TYPES = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")


def _valid_name(value: object) -> bool:
    return type(value) is str and _NAME.fullmatch(value) is not None


def _copy_object(value: dict) -> dict:
    """Bound the compact UTF-8 representation and detach plugin-owned data."""
    if type(value) is not dict:
        raise ValueError("expected a JSON object")
    encoder = json.JSONEncoder(allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    data = bytearray()
    try:
        for chunk in encoder.iterencode(value):
            data.extend(chunk.encode("utf-8"))
            if len(data) > MAX_JSON_BYTES:
                raise ValueError("tool payload exceeds limit")
        result = json.loads(data)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(f"expected valid JSON of at most {MAX_JSON_BYTES} bytes") from None
    # Reject implicit conversions such as integer keys to strings and tuples to lists.
    if result != value:
        raise ValueError("tool payload requires JSON types")
    return result


@dataclass(frozen=True)
class _Tool:
    description: str
    agents: frozenset[str]
    parameters: dict[str, ParameterType]
    handler: Handler


class ToolRegistry:
    """The harness supplies the authenticated role separately from model arguments."""

    def __init__(self) -> None:
        self._tools: dict[str, _Tool] = {}

    def register(
        self,
        name: str,
        *,
        description: str,
        agents: Collection[str],
        parameters: Mapping[str, ParameterType],
        handler: Handler,
    ) -> None:
        """Register handler(args) -> dict with required scalar fields and no extras."""
        if not _valid_name(name) or name in self._tools:
            raise ValueError("invalid or duplicate tool name")
        if type(description) is not str or not description.strip() or not callable(handler):
            raise ValueError("expected a description and callable handler")
        if (not isinstance(agents, Collection) or isinstance(agents, str)
                or not agents or not all(_valid_name(role) for role in agents)):
            raise ValueError("expected an explicit, nonempty agent allowlist")
        if not isinstance(parameters, Mapping) or any(
            not _valid_name(key) or type(kind) is not str or kind not in _TYPES
            for key, kind in parameters.items()
        ):
            raise ValueError("invalid parameter schema")
        self._tools[name] = _Tool(description, frozenset(agents), dict(parameters), handler)

    def schemas(self, agent: str) -> list[dict]:
        """Return fresh function declarations visible to this role."""
        if not _valid_name(agent):
            return []
        return [
            {
                "type": "function",
                "name": name,
                "description": tool.description,
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": {k: {"type": v} for k, v in tool.parameters.items()},
                    "required": list(tool.parameters),
                    "additionalProperties": False,
                },
            }
            for name, tool in self._tools.items()
            if agent in tool.agents
        ]

    def invoke(self, agent: str, name: str, args: dict) -> dict:
        """Check the role and closed schema on every call, even for hidden tools."""
        tool = self._tools.get(name) if _valid_name(name) else None
        if tool is None or not _valid_name(agent) or agent not in tool.agents:
            raise ValueError("tool unavailable to this agent")
        if type(args) is not dict or args.keys() != tool.parameters.keys():
            raise ValueError("arguments must match the declared fields")
        # Exact types keep Python's bool subclass out of integer and number fields.
        if any(type(args[key]) not in _TYPES[kind] for key, kind in tool.parameters.items()):
            raise ValueError("incorrect tool argument type")
        payload = _copy_object(args)
        try:
            result = tool.handler(payload)
        except Exception:
            raise ValueError("tool handler failed") from None
        return _copy_object(result)


def demo_tools() -> ToolRegistry:
    """Create two offline, read-only tools for the synthetic CHG-1842 scenario."""
    tools = ToolRegistry()
    location = {"cluster": "stage-01", "namespace": "shop", "deployment": "cart"}
    tools.register(
        "read_ticket",
        description="Read synthetic change ticket CHG-1842 and its requested target.",
        agents={"planner", "runner"},
        parameters={},
        handler=lambda _: {
            "ticket": "CHG-1842",
            "from_replicas": 3,
            "target": {**location, "replicas": 5},
        },
    )
    tools.register(
        "inspect_deployment",
        description="Read the simulated current state of the staging cart deployment.",
        agents={"runner"},
        parameters={},
        handler=lambda _: {**location, "replicas": 3, "uid": "U1", "resourceVersion": "R1"},
    )
    return tools
