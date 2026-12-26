"""Single-project Console control plane and one bounded local inference worker."""
from contextlib import closing, ExitStack
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import threading
import time

from . import studio_model
from .archive import _json
from .chat_commands import Unconfirmed
from .studio_native import NativeError, StudioNative
from .studio_store import StudioError, StudioStore

PROJECT = "pam-agents"
OWNER = "user:reviewer@pam.local"
PREFIX = "/agent-studio/v1"
ORIGIN = "http://localhost:4000"
_ALLOWED = re.compile(r"/(?:state|agents|agents/[a-f0-9]{32}/(?:run|delete)|runs/[a-f0-9]{32}"
                      r"(?:/(?:pause|resume|cancel|approve|reject|rerun))?)")


def authorize(token, *, conversations=False):
    """The live Authorize RPC binds the current user's token to one exact permission."""
    if not re.fullmatch(r"[a-f0-9]{32}", token or ""):
        return None
    project = "pam-chat" if conversations else PROJECT
    permissions = ["PROJECT_LIST_REPO", "REPO_READ"] if conversations else ["PROJECT_LIST_REPO"]
    body = dict(resource=dict(type="PROJECT", name=project), permissions=permissions)
    try:
        with closing(http.client.HTTPConnection("pam-console-http", 1659, timeout=4)) as client:
            client.request("POST", "/api/auth_v2.API/Authorize", json.dumps(body), {
                "Content-Type": "application/json", "authn-token": token})
            with client.getresponse() as response:
                if response.status != 200:
                    return None
                result = _json(response.read(8193))
        if (result.get("authorized") is True and result.get("principal") == OWNER
                and sorted(result.get("satisfied") or []) == sorted(permissions) and result.get("missing") == []):
            return OWNER
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        pass
    return None


def local_ready():
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", 18450, timeout=1)) as client:
            client.request("GET", "/health")
            with client.getresponse() as response:
                return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


class Cancelled(Exception):
    pass


class Studio:
    def __init__(self, store, native, config):
        self.store = store
        self.native = native
        self.config = config

    def models(self):
        available = local_ready()
        astra = bool(self.config.get("astra_key"))
        return [
            dict(id="local", name="Qwen 2.5 · 0.5B", available=available, detail=(
                "Local CPU inference. No API fee. Best for short tasks." if available else
                "Local model is starting or unavailable.")),
            dict(id="astra", name="GPT-6.3 Astra", available=astra, detail=(
                "Remote API. Sends instructions, task and selected file content. Usage charges may apply."
                if astra else "Requires a funded API key configured by the operator.")),
            dict(id="demo", name="Scripted demo", available=True,
                 detail="Deterministic example without model inference or API fees.")]

    def request(self, owner, route, body):
        if owner != OWNER:
            raise PermissionError
        if body is None:
            if route == "/state":
                return dict(self.store.state(owner), models=self.models(), project=PROJECT,
                            repos=["agent-inputs", "agent-reports"])
            if re.fullmatch("/runs/[a-f0-9]{32}", route):
                return self.store.detail(owner, route.rsplit("/", 1)[1])
            raise StudioError("Unknown endpoint.")
        if route == "/agents" and isinstance(body.get("definition"), dict):
            if body["definition"].get("model") == "astra" and not self.config.get("astra_key"):
                raise StudioError("Astra requires a configured API key with available credits.")
        return self.store.mutate(owner, route, body)

    def execute(self, run):
        """A worker owns generation. A single atomic transition fences publication."""
        rid, owner, d = run["id"], run["owner"], run["definition"]
        store, native = self.store, self.native
        deadline = time.monotonic() + d["timeout_s"] - run["elapsed_s"]
        publishing = False

        def check(enforce=True):
            nonlocal deadline
            state = store.status(rid)
            if state == "paused":
                start = time.monotonic()
                while state == "paused":
                    time.sleep(0.1)
                    state = store.status(rid)
                deadline += time.monotonic() - start
                if state == "running" and enforce:
                    require_access()
            if state not in ("running", "publishing"):
                raise Cancelled()
            if enforce and not publishing and time.monotonic() >= deadline:
                raise StudioError("Time budget reached. Increase the timeout or shorten the task.")

        def emit(actor, kind, message, data=None):
            while True:
                check()
                if kind == "start" and "read" in d["tools"]:
                    # A specialist and the main model receive separate requests.
                    require_access()
                    check()
                if store.emit(rid, actor, kind, message, data):
                    return

        def finish(status, error=""):
            while True:
                check(status != "failed")
                if store.finish(rid, status, error):
                    return
                if store.status(rid) == "running" and status != "failed":
                    raise StudioError("Could not finalize this result.")

        def require_access():
            if owner != OWNER or not native.permitted(owner):
                raise StudioError("Project access could not be verified. Check the agent publisher and project grant.")

            repos = {d["repo"]} if "read" in d["tools"] else set()
            if "publish" in d["tools"]:
                repos.update(("agent-reports", "agent-review"))
            if any(not native.repo_permitted(owner, repo) for repo in sorted(repos)):
                raise StudioError("Repository access could not be verified. Check the project grants.")

        try:
            try:
                check()
                require_access()
                if run["approved"]:
                    output = run["output"]
                else:
                    if d["model"] == "astra" and not self.config.get("astra_key"):
                        raise StudioError("Astra is unavailable. Configure an API key with available credits.")
                    context = ""
                    if "read" in d["tools"]:
                        emit("root", "tool", "Reading the selected PFS revision.")
                        context = native.read(d["repo"], d["path"], emit)
                    check()
                    output = studio_model.generate(d, context, emit, check, config=self.config)
                    if d["approval"]:
                        finish("waiting_approval")
                        return
                if "publish" in d["tools"]:
                    require_access()
                    finish("publishing")
                    publishing = True
                    require_access()
                    native.publish(rid, output, emit)
                finish("completed")
            except (StudioError, NativeError, studio_model.ModelError) as error:
                finish("failed", str(error))
            except Cancelled:
                raise
            except Exception:
                # Never persist provider, subprocess, session or transport diagnostics.
                finish("failed", "Check the original PFS commit and job before trying again."
                       if publishing else "Run interrupted. Check the local worker.")
        except Cancelled:
            return

    def work(self):
        while True:
            run = self.store.take()
            if run:
                self.execute(run)
            else:
                time.sleep(0.4)

    def schedules(self):
        while True:
            self.store.tick()
            time.sleep(2)


class StudioHTTP(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, studio, mirror=None):
        self.mirror = mirror
        self.studio = studio
        self.workers = []
        super().__init__(("127.0.0.1", port), Handler)

    def handle_error(self, request, client_address):
        # HTTP errors may contain untrusted headers. Close without logging them.
        pass


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass

    def _reply(self, code, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        if self.path == "/health" and self.command == "GET":
            ready = all(w.is_alive() for w in self.server.workers)
            return self._reply(200 if ready else 503, {"healthy": ready})
        route = self.path.removeprefix(PREFIX)
        pattern = ("/conversations(?:/([a-f0-9]{32}))?" if self.command == "GET"
                   else "/conversations/(turns|stop)")
        conversation = self.server.mirror is not None and re.fullmatch(pattern, route)
        if self.path == route or not (conversation or _ALLOWED.fullmatch(route)):
            return self._reply(404, {"error": "Unknown endpoint."})
        try:
            if (len(self.headers.get_all("authn-token", [])) != 1
                    or not re.fullmatch("[a-f0-9]{32}", self.headers.get("authn-token", ""))
                    or len(self.headers.get_all("Origin", [])) > 1
                    or len(self.headers.get_all("Sec-Fetch-Site", [])) > 1
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                    or self.headers.get("Origin", ORIGIN) != ORIGIN):
                raise PermissionError
            if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                    or len(self.headers.get_all("Content-Length", [])) > 1
                    or not re.fullmatch(r"0|[1-9][0-9]{0,4}", self.headers.get("Content-Length", "0"))):
                raise ValueError
            size = int(self.headers.get("Content-Length", "0"))
            if self.command == "POST":
                if self.headers.get("Origin") != ORIGIN:
                    raise PermissionError
                if (len(self.headers.get_all("Content-Type", [])) != 1
                        or self.headers.get_content_type() != "application/json" or not 0 < size <= 65536):
                    raise ValueError
            elif size:
                raise ValueError
            raw = self.rfile.read(size) if size else b""
            if len(raw) != size:
                raise ValueError
            body = _json(raw) if size else None
            if size and type(body) is not dict:
                raise ValueError
            owner = (authorize(self.headers["authn-token"], conversations=True) if conversation
                     else authorize(self.headers["authn-token"]))
            if owner != OWNER:
                raise PermissionError
            if conversation and body is not None:
                result = self.server.mirror.commands.request(conversation[1], body)
            elif conversation:
                result = self.server.mirror.read(conversation[1])
            else:
                result = self.server.studio.request(owner, route, body)
        except PermissionError:
            return self._reply(403, {"error": "Sign in with an authorized project account."})
        except Unconfirmed as error:
            return self._reply(503, {"error": str(error)})
        except StudioError as error:
            return self._reply(409, {"error": str(error)})
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return self._reply(400, {"error": "Invalid request."})
        except Exception:
            return self._reply(503, {"error": "Service unavailable. Refresh to check run status."})
        self._reply(200, result)

    do_GET = do_POST = _handle


def main():
    os.umask(0o077)
    data = Path("/data/agents")
    data.mkdir(exist_ok=True, mode=0o700)
    data.chmod(0o700)
    key = Path("/astra/api-key")
    config = dict(local_url="http://127.0.0.1:18450/v1/chat/completions", local_model="qwen-local",
                  astra_url="https://api.openai.com/v1/chat/completions", astra_model="gpt-6.3-astra",
                  astra_key=key.read_text().strip() if key.exists() else "")
    native = StudioNative(Path("/usr/local/bin/pachctl"), Path("/native"))
    with closing(StudioStore(data / "studio.db")) as store, ExitStack() as stack:
        mirror = None
        ingress_key = Path("/chat-ingress/key")
        if ingress_key.exists():
            from .chat_console import ingress
            bridge = stack.enter_context(ingress(data / "conversations.db", ingress_key.read_text().strip()))
            mirror = bridge.mirror
        studio = Studio(store, native, config)
        with StudioHTTP(18449, studio, mirror) as http:
            for target in (studio.work, studio.schedules):
                thread = threading.Thread(target=target, daemon=True)
                http.workers.append(thread)
                thread.start()
            http.serve_forever()


if __name__ == "__main__":
    main()
