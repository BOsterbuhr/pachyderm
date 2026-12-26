"""Offline CHG-1842 gateway. No network adapter, credentials or deployment switch."""
from collections.abc import Callable
from dataclasses import dataclass

from .grants import Principal, Scale, SimulatedGrants
from .manager import canonical


@dataclass(frozen=True, slots=True)
class ScalePatch:
    """One immutable synthetic request. The attempt ID is local ledger metadata."""

    attempt: str
    body: bytes
    cluster: str = "stage-01"
    method: str = "PATCH"
    path: str = "/apis/apps/v1/namespaces/shop/deployments/cart/scale"
    content_type: str = "application/json-patch+json"


@dataclass(frozen=True, slots=True)
class SimulatedRoute:
    """Trusted test fixture describing the effective client and mesh policy."""

    send_once: Callable[[ScalePatch], int]
    cluster: str
    client_retries: int
    mesh_retries: int
    follow_redirects: bool


def _check_route(route):
    if (type(route) is not SimulatedRoute or not callable(route.send_once)
            or type(route.cluster) is not str or route.cluster != "stage-01"
            or type(route.client_retries) is not int or route.client_retries != 0
            or type(route.mesh_retries) is not int or route.mesh_retries != 0
            or route.follow_redirects is not False):
        raise PermissionError("Staging gateway disabled or unsafe route")


def _send_scale(route: SimulatedRoute, attempt: str, approved: Scale) -> int:
    # Callers supply the canonical Scale after validating the submission.
    # Test and replace in a single operation to avoid a read/write race.
    patch = [
        dict(op="test", path="/metadata/uid", value=approved.uid),
        dict(op="test", path="/metadata/resourceVersion", value=approved.resource_version),
        dict(op="test", path="/spec/replicas", value=approved.previous),
        dict(op="replace", path="/spec/replicas", value=approved.replicas),
    ]
    return route.send_once(ScalePatch(attempt, canonical(patch).encode("utf-8")))


def simulate_scale(grants: SimulatedGrants, writer: Principal, digest: str, submitted: Scale,
                   *, route: SimulatedRoute | None = None) -> str:
    """Consume one approval before dispatch. Return an attempt ID even on lost reply."""
    if grants.scope != ("shop", "fixture"):
        raise PermissionError("Unexpected staging exercise authority")
    _check_route(route)

    def send(attempt: str, approved: Scale) -> int:
        return _send_scale(route, attempt, approved)

    return grants.dispatch(writer, digest, submitted, send)
