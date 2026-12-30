"""Bind Manager requests to the operator's current pachctl project and deployment."""
import re

from .models import parse_json
from .pachctl_runner import CommandError, run


def _object(raw):
    try:
        obj = parse_json(raw.decode())
        if type(obj) is dict:
            return obj
    except (ValueError, RecursionError):
        pass
    raise CommandError("Invalid pachctl context or cluster response.")


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)


def active(binary: str) -> dict:
    """Return only the public selection. The raw context can contain credentials."""
    try:
        raw = run(binary, ["config", "get", "active-context"], b"", timeout=5)
        name = raw.decode().removesuffix("\n")
    except (CommandError, ValueError):
        raise CommandError("Unable to read the active pachctl context.") from None
    if name == "NONE":
        raise CommandError("Select a valid active pachctl context.")
    return describe(binary, name)


def describe(binary: str, context: str) -> dict:
    """Look up one exact context name, including address aliases created by pachctl connect."""
    if (type(context) is not str or not 0 < len(context) <= 512
            or context != context.strip() or not context.isprintable()):
        raise CommandError("Expected a valid pachctl context name.")
    try:
        raw = run(binary, ["config", "get", "context", "--", context], b"", timeout=5)
    except CommandError:
        raise CommandError("Unable to read the selected pachctl context.") from None
    profile = _object(raw)
    project = profile.get("project", "")
    deployment = profile.get("cluster_deployment_id", "")
    if project == "":
        project = "default"
    if not _identifier(project) or (deployment != "" and not _identifier(deployment)):
        raise CommandError("Invalid pachctl project or deployment ID.")
    result = dict(context=context, project=project)
    if deployment:
        result["deployment_id"] = deployment
    return result


def verify(binary: str, target: dict) -> dict:
    """Match the live cluster even when the caller overrides the configured PACHD_ADDRESS."""
    if (type(target) is not dict or not _identifier(target.get("project"))
            or not _identifier(target.get("deployment_id"))):
        raise CommandError("Manager must report a project and deployment ID.")
    current = active(binary)
    if current["project"] != target["project"]:
        raise CommandError("The active pachctl project does not match the Manager project.")
    deployment = target["deployment_id"]
    if current.get("deployment_id", deployment) != deployment:
        raise CommandError("The configured pachctl deployment does not match the Manager deployment.")
    try:
        raw = run(binary, ["inspect", "cluster", "--raw"], b"", timeout=15)
    except CommandError:
        raise CommandError("Unable to inspect the active pachctl cluster.") from None
    if _object(raw).get("deployment_id") != deployment:
        raise CommandError("The live pachctl deployment does not match the Manager deployment.")
    return dict(current, deployment_id=deployment)
