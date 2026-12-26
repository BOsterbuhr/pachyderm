"""In-process bridge for explicit list_tools and call_tool requests.

The trusted host admits one simulated tree and selects one actor per adapter.
Hosts resuming a run must share the Store and Journal files, admission key,
manager, goal and budget. Keep these objects and the verifier outside the model.
Only pass decoded tool requests across the boundary. This is not an MCP server
and cannot observe private delegation by another host.
"""

from collections.abc import Callable
from dataclasses import InitVar, dataclass, field
import re

from .archive import _SECRET
from .catalog import catalog, validate_call
from .journal import Journal
from .native_identity import Principal, _SUBJECT, _valid_principal
from .review_feed import create_review_tree
from .store import Store
from .tree import AgentTree, MAX_AGENTS, MAX_TURNS, TOOLS


VERSION = catalog({})["version"]
_CALL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _request(request, tools):
    if (type(request) is not dict or request.keys() != {"name", "arguments"}
            or type(request["arguments"]) is not dict
            or request["arguments"].keys() != {"args", "reason"}):
        raise ValueError("Invalid host request")
    call = validate_call(dict(tool=request["name"], **request["arguments"]), tools)
    if (call["args"].get("path", "").startswith("/")
            or any(_SECRET.search(value) for value in (call["reason"], *call["args"].values()))):
        raise ValueError("Expected public input and relative artifact paths")
    return call


@dataclass(frozen=True, slots=True, kw_only=True)
class HostAdapter:
    """Host-owned admission. Never construct from a client's request.

    verify(run_id, actor) must reauthenticate the caller, authorize that exact
    run and actor, and return its verified native_identity.Principal. Supply the
    same manager on admission. Revocation also denies cached responses.
    """

    store: Store
    journal: Journal
    manager: Principal
    actor: str
    verify: Callable[[str, str], Principal]
    key: InitVar[str]
    goal: InitVar[str]
    budget: InitVar[int] = MAX_TURNS
    run_id: str = field(init=False)

    def __post_init__(self, key, goal, budget):
        owner = self.manager
        if (type(owner) is not Principal or owner.role != "manager" or not callable(self.verify)
                or type(owner.subject) is not str or not _SUBJECT.fullmatch(owner.subject)
                or type(owner.principal) is not str or not _valid_principal(owner.principal)
                or type(self.actor) is not str
                or self.actor not in {f"a{i}" for i in range(1, MAX_AGENTS + 1)}):
            raise PermissionError("host_denied")
        # Pin ownership in the manager's immutable spec. A different host can't
        # claim an existing run by selecting the same key in a different scope.
        tree = create_review_tree(
            self.store, goal, key, tenant=owner.tenant, project=owner.project, budget=budget,
            profile=dict(version=VERSION, subject=owner.subject, principal=owner.principal))
        object.__setattr__(self, "run_id", tree.run_id)

    def _authorized_tree(self):
        try:
            current = self.verify(self.run_id, self.actor)
            if type(current) is not Principal or current != self.manager:
                raise PermissionError
        except Exception:
            raise PermissionError("host_denied") from None
        return AgentTree(self.store, self.run_id)

    def _available(self, context):
        if context is None or context["agent"]["id"] != self.actor:
            raise PermissionError("host_denied")
        return context["tools"] if context["remaining"] else {}

    def list_tools(self):
        """Return a fresh catalog restricted to this actor's current turn."""
        checkpoint, context = self._authorized_tree().context()
        document = catalog(self._available(context))
        for tool in document["tools"]:
            if tool["name"] == "pfs_put":
                fields = tool["inputSchema"]["properties"]["args"]["properties"]
                fields["path"]["not"] = {"pattern": "^/"}
        return dict(document, checkpoint=checkpoint)

    def call_tool(self, request, *, version, checkpoint, call_id):
        """Submit {name, arguments} with the host's original turn and stable call ID.

        Retry only the identical envelope. An unknown outcome needs independent
        reconciliation. Never substitute a fresh ID for an unresolved call.
        """
        tree = self._authorized_tree()
        if (type(version) is not str or version != VERSION or type(checkpoint) is not int or checkpoint < 0
                or type(call_id) is not str or not _CALL_ID.fullmatch(call_id)):
            raise ValueError("Invalid host envelope")
        current, context = tree.context()
        if checkpoint > current:
            raise ValueError("Future checkpoint")
        # An earlier call can be replayed after a handoff or completion. Only a
        # matching journal receipt can answer it, never a new tree operation.
        if checkpoint < current:
            events = self.journal.events(self.manager.tenant, self.run_id)
            if not any(event["call_id"] == call_id for event in events):
                raise ValueError("stale_checkpoint")
            tools = TOOLS
        else:
            tools = self._available(context)
        call = _request(request, tools)
        binding = dict(version=version, checkpoint=checkpoint, project=self.manager.project, **call)

        def execute():
            if checkpoint != current:
                raise RuntimeError("Lost replay receipt")
            try:
                result = tree.apply(checkpoint, call)
            except ValueError:
                # Simulation validation failures have no committed tool result.
                # Save the refusal so redelivery cannot spend another turn.
                return {"error": "tool_rejected"}
            return dict(version=version, checkpoint=checkpoint + 1, call_id=call_id, result=result)

        receipt = self.journal.invoke(self.manager.tenant, self.run_id, self.actor,
                                      call_id, call["tool"], binding, execute)
        if "error" in receipt:
            raise ValueError(receipt["error"])
        return receipt
