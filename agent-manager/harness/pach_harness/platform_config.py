"""Validated, process-scoped settings for the single-project Manager."""
from dataclasses import dataclass, field
import os
import re

from .models import parse_json


_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_LABEL = r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
_IMAGE = r"[a-z0-9][a-z0-9._:/-]*@sha256:[a-f0-9]{64}"


def _dns(name):
    return len(name) <= 253 and all(re.fullmatch(_DNS_LABEL, part) for part in name.split("."))


def _selector(values):
    if type(values) is not dict:
        return False
    for key, value in values.items():
        domain, sep, label = key.rpartition("/")
        if ((sep and not _dns(domain)) or not re.fullmatch(_LABEL, label)
                or type(value) is not str or (value and not re.fullmatch(_LABEL, value))):
            return False
    return True


def _endpoint(value, *, browser=False):
    match = re.fullmatch(r"(https?|grpcs?)://([a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?", value)
    if not match or not _dns(match[2]) or (match[3] and int(match[3]) > 65535):
        return False
    scheme, host, port = match.groups()
    if browser:
        # Browsers omit default ports when serializing the Origin header.
        return ((scheme == "https" and port != "443") or
                (scheme == "http" and host in ("localhost", "127.0.0.1") and port != "80"))
    return scheme in ("grpc", "grpcs") and port is not None


@dataclass(frozen=True)
class Settings:
    portable: bool = False
    project: str = "pam-chat"
    reviewer: str = "user:reviewer@pam.local"
    origin: str = "http://localhost:4000"
    model: str = "llama-3.1-8b-instruct"
    driver: str = "vm"
    address: str = ""
    deployment: str = ""
    host: str = "pam-manager"
    image: str = ""
    selector: dict = field(default_factory=dict)

    @classmethod
    def load(cls, env):
        enabled = env.get("PAM_PORTABLE", "false")
        if enabled == "false":
            return cls()
        if enabled != "true":
            raise ValueError("Expected PAM_PORTABLE=true or false.")

        def setting(name, valid, default=""):
            value = env.get(name, default)
            if not valid(value):
                raise ValueError(f"Missing or invalid {name}.")
            return value

        def pattern(name, regex):
            return setting(name, lambda s: re.fullmatch(regex, s))

        try:
            selector = parse_json(env.get("PAM_PPS_NODE_SELECTOR", "{}"))
            if not _selector(selector):
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Invalid PAM_PPS_NODE_SELECTOR.") from None
        return cls(
            portable=True,
            # PPS validates <project>-agent-<24-char name>-v<9-digit revision>-v99 as a DNS label.
            project=pattern("PAM_PROJECT", r"[a-z0-9](?:[-a-z0-9]{0,15}[a-z0-9])?"),
            reviewer=pattern("PAM_REVIEWER", r"user:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+"),
            origin=setting("PAM_CONSOLE_ORIGIN", lambda s: _endpoint(s, browser=True)),
            model=setting("PAM_MODEL_NAME", lambda s: s != "builtin" and
                          re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", s), cls.model),
            driver=pattern("PAM_SANDBOX_DRIVER", "kubernetes"),
            address=setting("PAM_PACHD_ADDRESS", _endpoint),
            deployment=pattern("PAM_DEPLOYMENT_ID", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"),
            host=setting("PAM_MANAGER_HOST", _dns),
            image=pattern("PAM_PPS_IMAGE", _IMAGE),
            selector=selector,
        )

    def browser(self):
        return dict(project=self.project, reviewer=self.reviewer, origin=self.origin,
                    model=self.model, driver=self.driver)

    def publisher(self, source):
        """Allow only the target context. Do not inherit active transactions or forwards."""
        try:
            profile = parse_json(source)
            v2 = profile["v2"]
            contexts = v2["contexts"]
            ctx = contexts["pam"]
            if (profile.keys() != {"v2"} or v2.keys() - {"metrics", "active_context", "contexts"}
                    or v2.get("metrics", False) is not False or v2["active_context"] != "pam"
                    or contexts.keys() != {"pam"} or ctx.keys() - {
                        "pachd_address", "project", "cluster_deployment_id", "session_token", "server_cas"}
                    or ctx["project"] != self.project or ctx["pachd_address"] != self.address
                    or ctx["cluster_deployment_id"] != self.deployment
                    or not re.fullmatch(r"[0-9a-f]{32}", ctx["session_token"])
                    or type(ctx.get("server_cas", "")) is not str):
                raise ValueError
            return profile
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            raise ValueError("Invalid Manager publisher or target mismatch.") from None

    def binding(self, robot):
        """A token or public URL may rotate without changing the pinned PPS definitions."""
        if not self.portable:
            return None
        return dict(deployment=self.deployment, project=self.project, robot=robot, host=self.host,
                    image=self.image, selector=self.selector, driver=self.driver, model=self.model)


CONFIG = Settings.load(os.environ)
