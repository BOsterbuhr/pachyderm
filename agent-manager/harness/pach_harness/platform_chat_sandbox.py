"""One credential-free Kubernetes Job per authorized model-chat tool invocation.

The manager only brokers verified requests, never imports or executes the guest.
The command in the Job is fixed. Only an admitted offline Pod may receive a
single-use ConfigMap containing the source and bounded text inputs. Treat every
byte returned by a guest as untrusted, including the process exit status.
"""
import base64
import os
from pathlib import Path
import re
from uuid import uuid4
import zlib

from . import kube_sandbox as kube
from .chat_adapter import decode


class SandboxError(RuntimeError):
    """Only static, public diagnostics may leave the broker."""


_GUEST = Path(__file__).with_name("platform_chat_sandbox_guest.py")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_LIMIT = 16384


def _settings():
    if os.environ.get("PAM_CHAT_SANDBOX") != "kubernetes":
        raise SandboxError("Offline code execution is disabled.")
    settings = kube.Settings.load()
    if settings.namespace in {"default", "kube-system", "kube-public", "kube-node-lease"}:
        raise SandboxError("Use a dedicated guest namespace.")
    return settings


def available():
    """Report local configuration only. Every run rechecks the actual policy."""
    try:
        settings = _settings()
        return (_GUEST.is_file() and (kube._SA / "token").is_file() and (kube._SA / "ca.crt").is_file()
                and (kube._SA / "namespace").read_text().strip() != settings.namespace)
    except (OSError, ValueError, KeyError, SandboxError, kube.AgentError):
        return False


def _text(s, limit):
    return type(s) is str and "\x00" not in s and len(s.encode()) <= limit


def _files(files):
    return (type(files) is dict and len(files) <= 8
            and all(type(name) is str and _NAME.fullmatch(name) and _text(value, _LIMIT)
                    for name, value in files.items())
            and sum(len(v.encode()) for v in files.values()) <= _LIMIT)


def _result(message):
    # Bound decompression even when a guest bypasses its collector entirely.
    if type(message) is not str or len(message) > 4000:
        raise ValueError
    stream = zlib.decompressobj()
    raw = stream.decompress(base64.b64decode(message, validate=True), 32769)
    if len(raw) > 32768 or not stream.eof or stream.unused_data:
        raise ValueError
    result = decode(raw)
    if (result.keys() != {"exit_code", "stdout", "stderr", "files"}
            or type(result["exit_code"]) is not int or not -127 <= result["exit_code"] <= 255
            or not _text(result["stdout"], 2048) or not _text(result["stderr"], 2048)
            or not _files(result["files"])):
        raise ValueError
    return result


class _Attempt(kube.Attempt):
    def _observe(self, pod):
        super()._observe(pod)
        if pod["spec"].get("nodeSelector") != self.pod.get("nodeSelector"):
            raise SandboxError("Sandbox placement changed.")


def run(language, code, files, cancel, timeout=30):
    """Execute Python or POSIX shell in a disposable guest and verify disposal."""
    def check():
        if cancel.is_set():
            raise SandboxError("Sandbox execution cancelled.")

    check()
    try:
        if (language not in ("python", "shell") or not _text(code, _LIMIT) or not code.strip()
                or not _files(files) or type(timeout) is not int or not 1 <= timeout <= 300):
            raise SandboxError("Invalid sandbox language, source, time limit or text files.")
        settings = _settings()
        attempt = _Attempt(settings, kube.API(settings), uuid4().hex, False)
        pod = attempt.pod
        if host := os.environ.get("PAM_CHAT_SANDBOX_NODE"):
            if not re.fullmatch(kube._LABEL, host):
                raise SandboxError("Invalid guest node hostname.")
            pod["nodeSelector"] = {"kubernetes.io/hostname": host}
        pod["activeDeadlineSeconds"] = timeout + 90  # Include scheduling and volume setup.
        pod["securityContext"]["fsGroup"] = 1500
        pod["volumes"].append(dict(name="scratch", emptyDir=dict(medium="Memory", sizeLimit="16Mi")))
        container, = pod["containers"]
        container["volumeMounts"].append(dict(name="scratch", mountPath="/tmp"))
        container["command"][-1] = _GUEST.read_text(encoding="utf8")
        request = dict(language=language, code=code, files=files, timeout=timeout)
        message = attempt.run(request, check)
        check()
        result = _result(message)
        # Reserved supervisor failures cannot publish a partial workspace.
        # Keep the prior checkpoint so a correction can rerun with its inputs.
        if result["exit_code"] in (124, 125) and not result["files"]:
            result["files"] = files.copy()
        return dict(result, sandbox=attempt.name)
    except SandboxError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError,
            kube.HTTPException, kube.AgentError, zlib.error):
        raise SandboxError("Sandbox execution or cleanup unconfirmed. Check the guest Jobs and policy.") from None
