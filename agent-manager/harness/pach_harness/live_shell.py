"""One trusted synthetic Python step per fresh, local OpenShell sandbox."""

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import tempfile
import time
from uuid import uuid4

from .models import parse_json

VERSION = "0.1.10"
_DRIVERS = {"docker": "docker", "vm": "openshell-driver-vm"}
_LIMIT = 65536
_POLICY = {
    "version": 1,
    "filesystem_policy": {
        "include_workdir": False,
        "read_only": ["/bin", "/usr", "/lib", "/lib64", "/etc", "/dev/urandom"],
        "read_write": ["/tmp", "/dev/null"],
    },
    "landlock": {"compatibility": "hard_requirement"},
    "process": {"run_as_user": "1500", "run_as_group": "1500"},
    # Empty network_policies means deny all. OpenShell omits empty maps in JSON.
}
_SMOKE = """import json, os
print(json.dumps(dict(ok=True, uid=os.getuid(), gid=os.getgid())))
"""
# Run only on the guest. The actual program and payload travel through stdin,
# never through a shell argument. The Python hook catches accidental network
# use by our own steps. Isolation is enforced by the OpenShell runtime.
_BOOTSTRAP = """
import io, json, os, resource, sys
if (os.getuid(), os.getgid()) != (1500, 1500):
    raise SystemExit(71)
if any(k.startswith(('PACH', 'AWS_', 'KUBE', 'OPENAI_', 'ANTHROPIC_')) for k in os.environ):
    raise SystemExit(72)
if any(os.path.lexists(p) for p in ('/pfs', '/var/run/docker.sock', '/var/run/secrets/kubernetes.io')):
    raise SystemExit(73)
os.environ.clear()
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
resource.setrlimit(resource.RLIMIT_FSIZE, (65536, 65536))
def offline(event, args):
    if event.startswith(('socket.', 'subprocess.', 'os.exec', 'os.spawn', 'os.system')):
        raise PermissionError('offline step')
sys.addaudithook(offline)
request = json.load(sys.stdin)
sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(request['payload']).encode()))
exec(compile(request['source'], '<trusted-step>', 'exec'), {'__name__': '__main__'})
"""


class LiveShellError(RuntimeError):
    """No trusted result. Never include raw CLI output or step data."""


def _encode(value):
    try:
        return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    except (TypeError, ValueError, RecursionError):
        raise LiveShellError("invalid step JSON") from None


def _decode(data):
    try:
        return parse_json(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise LiveShellError("invalid OpenShell JSON") from None


class LiveOpenShell:
    def __init__(self, *, cli, home, gateway, image, driver="docker"):
        self.cli, self.home = Path(cli), Path(home)
        if (not self.cli.is_absolute() or not self.cli.is_file() or not os.access(self.cli, os.X_OK)
                or not self.home.is_absolute() or not self.home.is_dir()
                or self.home.resolve() == Path.home().resolve()):
            raise LiveShellError("provide an absolute executable and dedicated existing HOME")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", gateway):
            raise LiveShellError("invalid gateway name")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*@sha256:[a-f0-9]{64}", image) or ".." in image:
            raise LiveShellError("provide a digest-pinned image")
        if driver not in _DRIVERS:
            raise LiveShellError("unsupported OpenShell compute driver")
        self.gateway, self.image, self.driver = gateway, image, driver

    def _call(self, *args, data=b"", timeout=10, limit=256 * 1024):
        """Bound stdout while it arrives. Do not inherit credentials, contexts or stdin."""
        command = [str(self.cli), "--gateway", self.gateway, "--workspace", "default", *args]
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
        stage = " ".join(args[:2])
        try:
            with tempfile.TemporaryFile(dir=self.home) as stdin, selectors.DefaultSelector() as poll:
                stdin.write(data)
                stdin.seek(0)
                with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, cwd=self.home, env=env) as proc:
                    deadline = time.monotonic() + timeout
                    poll.register(proc.stdout, selectors.EVENT_READ)
                    out = bytearray()
                    try:
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0 or not poll.select(remaining):
                                raise LiveShellError(f"OpenShell {stage} timed out")
                            chunk = os.read(proc.stdout.fileno(), 16384)
                            if not chunk:
                                break
                            out.extend(chunk)
                            if len(out) > limit:
                                raise LiveShellError(f"OpenShell {stage} exceeded output limit")
                        if proc.wait(timeout=max(0, deadline - time.monotonic())):
                            raise LiveShellError(f"OpenShell {stage} exited {proc.returncode}")
                        return bytes(out)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
        except (OSError, subprocess.TimeoutExpired):
            raise LiveShellError(f"OpenShell {stage} unavailable") from None

    def _json(self, *args, **options):
        return _decode(self._call(*args, "-o", "json", **options))

    def probe(self):
        """Verify a private user registration before contacting its local gateway."""
        if self._call("--version").strip() != f"openshell {VERSION}".encode():
            raise LiveShellError(f"expected OpenShell CLI {VERSION}")
        profiles = self._json("gateway", "list")
        if not isinstance(profiles, list):
            raise LiveShellError("invalid gateway registrations")
        selected = [p for p in profiles if isinstance(p, dict) and p.get("name") == self.gateway]
        if len(selected) != 1:
            raise LiveShellError("dedicated gateway registration required")
        profile = selected[0]
        endpoint = profile.get("endpoint")
        if (profile.get("source") != "user" or profile.get("type") != "local"
                or profile.get("auth") != "mtls" or profile.get("is_remote") is not False
                or not isinstance(endpoint, str)
                or not re.fullmatch(r"https://(?:127\.0\.0\.1|localhost):[1-9][0-9]{0,4}/?", endpoint)):
            raise LiveShellError("local mTLS gateway required")
        info = self._json("gateway", "info")
        if (not isinstance(info, dict) or info.get("gateway") != self.gateway
                or info.get("server") != endpoint or info.get("version") != VERSION
                or info.get("status") != "healthy" or info.get("auth") is not None):
            raise LiveShellError(f"expected healthy local OpenShell gateway {VERSION}")
        drivers = info.get("compute_drivers")
        if (not isinstance(drivers, list) or len(drivers) != 1 or not isinstance(drivers[0], dict)
                or drivers[0].get("name") != self.driver or drivers[0].get("capabilities") != {
                    "driver_name": _DRIVERS[self.driver], "driver_version": VERSION}):
            raise LiveShellError(f"expected dedicated OpenShell {self.driver} driver {VERSION}")
        return dict(gateway=self.gateway, endpoint=endpoint, version=VERSION,
                    driver=self.driver, workspace="default")

    @staticmethod
    def _owned(item, name, nonce, expected_id):
        if (not isinstance(item, dict) or item.get("name") != name
                or item.get("workspace") != "default" or not isinstance(item.get("labels"), dict)
                or item["labels"].get("pam-attempt") != nonce
                or not isinstance(item.get("id"), str) or not item["id"]
                or (expected_id and item["id"] != expected_id)):
            raise LiveShellError(f"quarantined mismatched sandbox {name}")
        return item["id"]

    def _verify(self, name, nonce, sandbox_id):
        info = self._json("sandbox", "get", name)
        self._owned(info, name, nonce, sandbox_id)
        revision = info.get("revision")
        admission = info.get("configuration_admission")
        if admission is not None and (
                not isinstance(admission, dict) or admission.get("state") != "accepted"):
            raise LiveShellError(f"configuration not accepted for {name}")
        if (info.get("phase") != "Ready" or info.get("restart_policy") != "never"
                or info.get("parent") is not None or info.get("policy_source") != "sandbox"
                or type(revision) is not int or revision <= 0
                or type(info.get("current_policy_version")) is not int
                or info.get("current_policy_version") != revision
                or _encode(info.get("policy")) != _encode(_POLICY)):
            raise LiveShellError(f"sandbox readiness or policy mismatch for {name}")
        providers = self._json("sandbox", "provider", "list", name)
        if providers != {"providers": [], "next_page_token": ""}:
            raise LiveShellError(f"unexpected sandbox provider for {name}")
        return revision

    def _find(self, name, nonce, sandbox_id):
        page = self._json("sandbox", "list")
        if (not isinstance(page, dict) or page.get("next_page_token") != ""
                or not isinstance(page.get("sandboxes"), list)):
            raise LiveShellError("incomplete OpenShell inventory")
        matches = []
        for entry in page["sandboxes"]:
            if not isinstance(entry, dict) or not entry.get("name") or not entry.get("id"):
                raise LiveShellError("malformed OpenShell inventory")
            if entry["name"] == name or entry["id"] == sandbox_id:
                matches.append(self._owned(entry, name, nonce, sandbox_id))
        if len(matches) > 1:
            raise LiveShellError("ambiguous sandbox ownership")
        return matches[0] if matches else None

    def _dispose(self, name, nonce, sandbox_id):
        found = self._find(name, nonce, sandbox_id)
        if found:
            self._call("sandbox", "delete", name, timeout=30)
            for _ in range(20):
                if not self._find(name, nonce, found):
                    return
                time.sleep(0.5)
            raise LiveShellError(f"deletion unconfirmed for {name}")
        if not sandbox_id:
            raise LiveShellError(f"creation unconfirmed for {name}")

    def reap(self, name):
        """Recover a pending sandbox after the original broker process has stopped."""
        if not re.fullmatch(r"pam-[0-9a-f]{15}", name):
            raise LiveShellError("invalid recovery name")
        marker = self.home / (name + ".pending")
        state = _decode(marker.read_bytes())
        if state["gateway"] != self.probe() or state["name"] != name:
            raise LiveShellError("recovery target mismatch")
        self._dispose(name, state["nonce"], state["id"])
        marker.unlink()

    def run(self, *, source=None, payload=None):
        """Source must come from the trusted application, never a model or artifact."""
        if source is not None and (not isinstance(source, str) or not source.strip()):
            raise LiveShellError("expected trusted Python source")
        request = _encode(dict(source=source or _SMOKE, payload=payload))
        if len(request) > _LIMIT:
            raise LiveShellError("step input too large")
        gateway = self.probe()
        # The Docker driver caps names at 19 characters. Keep a separate full
        # nonce for ownership when the create response is lost.
        name, nonce = "pam-" + uuid4().hex[:15], uuid4().hex
        marker = self.home / (name + ".pending")
        state = dict(gateway=gateway, name=name, nonce=nonce, id=None)
        policy = _encode(_POLICY)
        with tempfile.NamedTemporaryFile(dir=self.home, suffix=".yaml") as file:
            file.write(policy)
            file.flush()
            self._call("policy", "lint", file.name)
            with marker.open("xb") as journal:
                journal.write(_encode(state))
            try:
                created = self._call(
                    "sandbox", "create", "--name", name, "--from", self.image,
                    "--label", "pam-attempt=" + nonce, "--policy", file.name,
                    "--cpu", "1", "--memory", "256Mi", "--no-auto-providers",
                    "--detach", "--no-tty", "--timeout", "120", "-o", "json",
                    "--", "/usr/bin/sleep", "180", timeout=180)
                state["id"] = self._owned(_decode(created), name, nonce, None)
                with tempfile.NamedTemporaryFile(dir=self.home, delete=False) as updated:
                    updated.write(_encode(state))
                os.replace(updated.name, marker)
                revision = self._verify(name, nonce, state["id"])
                raw = self._call(
                    "sandbox", "exec", name, "--timeout", "15", "--no-tty",
                    "--no-login-shell", "--workdir", "/tmp", "--",
                    "/usr/bin/env", "python3", "-I", "-B", "-S", "-c", _BOOTSTRAP,
                    data=request, timeout=25, limit=_LIMIT)
                result = _decode(raw)
                if source is None and _encode(result) != _encode({"ok": True, "uid": 1500, "gid": 1500}):
                    raise LiveShellError("unexpected sandbox smoke result")
                if self._verify(name, nonce, state["id"]) != revision:
                    raise LiveShellError("policy revision changed during execution")
            finally:
                try:
                    self._dispose(name, nonce, state["id"])
                except LiveShellError as error:
                    raise LiveShellError(f"recovery required for {name} ({error})") from error
                marker.unlink()
        return dict(**gateway, sandbox=name, sandbox_id=state["id"], image=self.image,
                    policy_sha256=hashlib.sha256(policy).hexdigest(), revision=revision,
                    step_sha256=hashlib.sha256(request).hexdigest(), result=result, deleted=True)
