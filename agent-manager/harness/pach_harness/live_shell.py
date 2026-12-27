"""One trusted application step per fresh, local OpenShell sandbox."""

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
from .sandbox_attempt import LiveShellCancelled, LiveShellError, SandboxAttempt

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


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)


class LiveOpenShell:
    """Local broker with optional durable accounting for a single manager claim.

    Supply the same attempt_id on all processes using the same private HOME.
    A reserved ID cannot run twice. Cancellation and successful cleanup cannot
    prove whether an interrupted command executed. Only the manager may issue
    a new attempt. Legacy callers without an ID retain manual reap(name).
    """

    def __init__(self, *, cli, home, gateway, image, driver="docker", attempt_id=None):
        """Pass a trusted 32-hex attempt ID for single-use, recoverable execution."""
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
        self._attempt = None
        if attempt_id is not None:
            self._attempt = SandboxAttempt(self.home, attempt_id, gateway=gateway,
                                           image=image, driver=driver, version=VERSION,
                                           workspace="default")

    def _call(self, *args, data=b"", timeout=10, limit=256 * 1024):
        """Bound stdout while it arrives. Do not inherit credentials, contexts or stdin."""
        command = [str(self.cli), "--gateway", self.gateway, "--workspace", "default", *args]
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
        stage = " ".join(args[:2])
        cancellable = self._attempt and stage in ("sandbox create", "sandbox exec")
        try:
            with tempfile.TemporaryFile(dir=self.home) as stdin, selectors.DefaultSelector() as poll:
                stdin.write(data)
                stdin.seek(0)
                if cancellable:
                    self._attempt.check_cancelled()
                with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, cwd=self.home, env=env) as proc:
                    deadline = time.monotonic() + timeout
                    poll.register(proc.stdout, selectors.EVENT_READ)
                    out = bytearray()
                    try:
                        while True:
                            if cancellable:
                                self._attempt.check_cancelled()
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise LiveShellError(f"OpenShell {stage} timed out")
                            if not poll.select(min(remaining, 0.2) if cancellable else remaining):
                                continue
                            chunk = os.read(proc.stdout.fileno(), 16384)
                            if not chunk:
                                break
                            out.extend(chunk)
                            if len(out) > limit:
                                raise LiveShellError(f"OpenShell {stage} exceeded output limit")
                        while proc.poll() is None:
                            if cancellable:
                                self._attempt.check_cancelled()
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise LiveShellError(f"OpenShell {stage} timed out")
                            try:
                                proc.wait(timeout=min(remaining, 0.2) if cancellable else remaining)
                            except subprocess.TimeoutExpired:
                                continue
                        if proc.returncode:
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
                or not _valid_id(item.get("id"))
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
        if (not isinstance(name, str) or not re.fullmatch(r"pam-[0-9a-f]{15}", name)
                or not isinstance(nonce, str) or not re.fullmatch("[a-f0-9]{32}", nonce)
                or (sandbox_id is not None and not _valid_id(sandbox_id))):
            raise LiveShellError("invalid sandbox ownership record")
        page = self._json("sandbox", "list")
        if (not isinstance(page, dict) or page.get("next_page_token") != ""
                or not isinstance(page.get("sandboxes"), list)):
            raise LiveShellError("incomplete OpenShell inventory")
        matches = []
        for entry in page["sandboxes"]:
            if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                    or not entry["name"] or not _valid_id(entry.get("id"))):
                raise LiveShellError("malformed OpenShell inventory")
            if entry["name"] == name or entry["id"] == sandbox_id:
                matches.append(self._owned(entry, name, nonce, sandbox_id))
        if len(matches) > 1:
            raise LiveShellError("ambiguous sandbox ownership")
        return matches[0] if matches else None

    def _dispose(self, name, nonce, sandbox_id):
        if not sandbox_id:
            raise LiveShellError(f"creation unconfirmed for {name}")
        found = self._find(name, nonce, sandbox_id)
        if found:
            self._call("sandbox", "delete", name, timeout=30)
            for _ in range(20):
                if not self._find(name, nonce, found):
                    return
                time.sleep(0.5)
            raise LiveShellError(f"deletion unconfirmed for {name}")

    def reap(self, name):
        """Recover a pending sandbox after the original broker process has stopped."""
        if self._attempt:
            raise LiveShellError("use reconcile() for a recorded attempt")
        if not re.fullmatch(r"pam-[0-9a-f]{15}", name):
            raise LiveShellError("invalid recovery name")
        marker = self.home / (name + ".pending")
        state = _decode(marker.read_bytes())
        if state["gateway"] != self.probe() or state["name"] != name:
            raise LiveShellError("recovery target mismatch")
        if state["id"] is None:
            # Legacy reap(name) is explicit approval for this recorded name
            # and nonce. Pin the adopted ID before sending the delete RPC.
            state["id"] = self._find(name, state["nonce"], None)
            if state["id"]:
                self._save_pending(marker, state)
        self._dispose(name, state["nonce"], state["id"])
        marker.unlink()

    def _save_pending(self, marker, state):
        with tempfile.NamedTemporaryFile(dir=self.home, delete=False) as updated:
            updated.write(_encode(state))
            updated.flush()
            os.fsync(updated.fileno())
        os.replace(updated.name, marker)

    def _journal(self):
        if self._attempt is None:
            raise LiveShellError("explicit attempt ID required")
        return self._attempt

    def status(self):
        """Read the local attempt without contacting or modifying the gateway."""
        return self._journal().status()

    def cancel(self):
        """Request cancellation durably. This cannot confirm remote termination."""
        self._journal().update(cancel=True)
        return self.status()

    def _cleanup(self, adopt_id=None):
        journal = self._journal()
        state = journal.update()
        if state["cleanup"] in ("not_required", "confirmed"):
            return
        if state["gateway"] != self.probe():
            raise LiveShellError("attempt gateway changed")
        name, nonce, sandbox_id = state["sandbox"], state["nonce"], state["sandbox_id"]
        if sandbox_id is None:
            # A lost create reply leaves the remote ID unknown. Never infer
            # non-creation from an empty list or adopt a similarly named guest.
            candidate = self._find(name, nonce, state["candidate_id"])
            if not candidate:
                raise LiveShellError(f"creation unconfirmed for {name}")
            if adopt_id is None:
                journal.update(candidate_id=candidate, cleanup="approval_required")
                return
            if adopt_id != candidate or adopt_id != state["candidate_id"]:
                raise LiveShellError("approval must match the recorded candidate")
            sandbox_id = candidate
            journal.update(sandbox_id=candidate, cleanup="unknown")
        elif adopt_id is not None and adopt_id != sandbox_id:
            raise LiveShellError("sandbox ID mismatch")
        self._dispose(name, nonce, sandbox_id)
        journal.update(cleanup="confirmed")

    def reconcile(self, *, adopt_id=None):
        """Clean up only this attempt and never rerun it.

        After a lost create reply, inspect the candidate_id returned with
        cleanup=approval_required. Only pass that exact ID as adopt_id after
        confirming ownership. Missing evidence remains unresolved.
        """
        journal = self._journal()
        with journal.owner():
            state = journal.update()
            if state["phase"] not in ("completed", "cancelled", "failed"):
                journal.update(finish=False)
            self._cleanup(adopt_id)
            return journal.status()

    def run(self, *, source=None, payload=None, respond=None):
        """Source must come from the trusted application, never a model or artifact.

        A recorded VM may request one host response. The trusted callback
        validates the guest request and returns data for the same fixed source.
        """
        if source is not None and (not isinstance(source, str) or not source.strip()):
            raise LiveShellError("expected trusted Python source")
        if respond is not None and (self._attempt is None or self.driver != "vm"
                                    or source is None or not callable(respond)):
            raise LiveShellError("a response requires a recorded VM step")
        request = _encode(dict(source=source or _SMOKE, payload=payload))
        if len(request) > _LIMIT:
            raise LiveShellError("step input too large")
        # The Docker driver caps names at 19 characters. Keep a separate full
        # nonce for ownership when the create response is lost.
        name, nonce = "pam-" + uuid4().hex[:15], uuid4().hex
        policy = _encode(_POLICY)
        if self._attempt is None:
            return self._launch(request, source is None, name, nonce, policy)
        with self._attempt.owner(new=True):
            self._attempt.start(name=name, nonce=nonce,
                                step_sha256=hashlib.sha256(request).hexdigest(),
                                policy_sha256=hashlib.sha256(policy).hexdigest())
            try:
                result = self._launch(request, source is None, name, nonce, policy, respond=respond)
            except BaseException as exc:
                self._attempt.update(finish=False, cancel=isinstance(
                    exc, (KeyboardInterrupt, LiveShellCancelled)))
                raise
            if self._attempt.update(finish=True)["cancel_requested"]:
                raise LiveShellCancelled("OpenShell attempt cancelled")
            return result

    def _launch(self, request, smoke, name, nonce, policy, *, respond=None):
        gateway = self.probe()
        marker = self.home / (name + ".pending")
        state = dict(gateway=gateway, name=name, nonce=nonce, id=None)
        journal = self._attempt
        with tempfile.NamedTemporaryFile(dir=self.home, suffix=".yaml") as file:
            file.write(policy)
            file.flush()
            self._call("policy", "lint", file.name)
            if journal:
                journal.update(phase="creating", gateway=gateway, cleanup="unknown")
            else:
                with marker.open("xb") as pending:
                    pending.write(_encode(state))
            try:
                created = self._call(
                    "sandbox", "create", "--name", name, "--from", self.image,
                    "--label", "pam-attempt=" + nonce, "--policy", file.name,
                    "--cpu", "1", "--memory", "256Mi", "--no-auto-providers",
                    "--detach", "--no-tty", "--timeout", "120", "-o", "json",
                    "--", "/usr/bin/sleep", "1200" if respond is not None else "180", timeout=180)
                state["id"] = self._owned(_decode(created), name, nonce, None)
                if journal:
                    journal.update(phase="created", sandbox_id=state["id"])
                    journal.check_cancelled()
                else:
                    self._save_pending(marker, state)
                revision = self._verify(name, nonce, state["id"])
                if journal:
                    journal.update(phase="executing", outcome="unknown")

                def execute(data):
                    raw = self._call(
                        "sandbox", "exec", name, "--timeout", "15", "--no-tty",
                        "--no-login-shell", "--workdir", "/tmp", "--",
                        "/usr/bin/env", "python3", "-I", "-B", "-S", "-c", _BOOTSTRAP,
                        data=data, timeout=25, limit=_LIMIT)
                    if journal:
                        journal.check_cancelled()
                    if self._verify(name, nonce, state["id"]) != revision:
                        raise LiveShellError("policy revision changed during execution")
                    return _decode(raw)

                result = execute(request)
                if smoke and _encode(result) != _encode({"ok": True, "uid": 1500, "gid": 1500}):
                    raise LiveShellError("unexpected sandbox smoke result")
                if respond is not None:
                    journal.check_cancelled()
                    reply = respond(result, journal.check_cancelled)
                    data = _encode(dict(source=_decode(request)["source"], payload=reply))
                    if len(data) > _LIMIT:
                        raise LiveShellError("step response too large")
                    journal.check_cancelled()
                    if self._verify(name, nonce, state["id"]) != revision:
                        raise LiveShellError("policy revision changed during host response")
                    result = execute(data)
            except (KeyboardInterrupt, LiveShellCancelled):
                if journal:
                    journal.update(cancel=True)
                raise
            finally:
                try:
                    if journal:
                        self._cleanup()
                        if journal.status()["cleanup"] != "confirmed":
                            raise LiveShellError("sandbox adoption requires approval")
                    else:
                        if state["id"] is None:
                            raise LiveShellError("creation unconfirmed, explicit reap required")
                        self._dispose(name, nonce, state["id"])
                        marker.unlink()
                except LiveShellError as error:
                    raise LiveShellError(f"recovery required for {name} ({error})") from error
        return dict(**gateway, sandbox=name, sandbox_id=state["id"], image=self.image,
                    policy_sha256=hashlib.sha256(policy).hexdigest(), revision=revision,
                    step_sha256=hashlib.sha256(request).hexdigest(), result=result, deleted=True)
