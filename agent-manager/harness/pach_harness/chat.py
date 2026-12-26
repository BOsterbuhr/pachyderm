"""Launch a browser and a private conversation harness, using the pilot by default."""
from contextlib import closing, contextmanager, ExitStack
import errno
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import webbrowser

from .chat_llama import MODEL, local_server as _llama
from .chat_model import code_budget
from .chat_server import ChatHTTP
from .chat_store import Chat, ChatError
from .models import ChatModel


_PILOT = ["kubectl", "--context", "docker-desktop", "--namespace", "pam-e237-pilot"]
_DEFAULT_DATA = Path(__file__).resolve().parents[2] / ".runtime" / "chat"
_OPENAI = "https://api.openai.com/v1/chat/completions"


def _pod(*, qwen=False):
    def get(*args):
        return subprocess.check_output([*_PILOT, "--request-timeout=6s", "get", *args],
                                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       text=True, timeout=10).strip()

    try:
        release = get("deployment/pachd", "-o",
                      r"jsonpath={.metadata.annotations.meta\.helm\.sh/release-name} {.status.readyReplicas}")
        if release != "pam-e237-pilot 1":
            raise ChatError("The local Pachyderm pilot is not ready. Check pachd in pam-e237-pilot.")
        result = get("pods", "-l", "app=console,pam=local-console", "--field-selector", "status.phase=Running",
                     "-o", 'jsonpath={range .items[*]}{.metadata.name}{" "}'
                     '{.status.containerStatuses[?(@.name=="studio")].ready}'
                     + ('{" "}{.spec.containers[?(@.name=="model")].image}{" "}'
                        '{.status.containerStatuses[?(@.name=="model")].ready}' if qwen else '')
                     + '{"\\n"}{end}')
    except (OSError, subprocess.SubprocessError):
        raise ChatError("Check kubectl and the docker-desktop pilot, or supply --model and --endpoint.") from None
    match = re.fullmatch(r"(console-[a-z0-9-]+) true" + (" pam-studio-model:qwen25-05b true" if qwen else ""), result)
    if not match:
        raise ChatError("Check that the local Agents Console deployment and requested services are ready.")
    return match[1]


@contextmanager
def _forward(resource, remote, local="", *, target=None):
    """Own only this process and the dynamic loopback port allocated by kubectl."""
    cmd = [*_PILOT, "port-forward", "--address=127.0.0.1", resource, f"{local}:{remote}"]
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    reader = None
    try:
        if not select.select([process.stdout], [], [], 12)[0]:
            raise ChatError("Timed out connecting to the pilot.")
        line = process.stdout.readline(256)
        match = re.fullmatch(rb"Forwarding from 127\.0\.0\.1:(\d+) -> " + str(target or remote).encode(), line.strip())
        if not match:
            raise ChatError("Could not open a pilot port. Check the deployment and the local ports.")
        port = int(match[1])
        # Drain kubectl's per-connection notices, without retaining requests or diagnostics.
        def drain():
            for _ in process.stdout:
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        yield process, port
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if reader:
            reader.join(timeout=1)
        process.stdout.close()


@contextmanager
def _tunnel():
    with _forward("pod/" + _pod(qwen=True), 18450) as (process, port):
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=8)) as client:
                client.request("GET", "/v1/models")
                with client.getresponse() as reply:
                    models = json.loads(reply.read(65536))
                    if reply.status != 200 or not any(row["id"] == "qwen-local" for row in models["data"]):
                        raise ValueError
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            raise ChatError("The pilot model is unavailable. Wait for Qwen to load and run the command again.") from None
        yield process, f"http://127.0.0.1:{port}/v1/chat/completions"


def _connect(root, stack):
    from .chat_native import native
    if not (root / "native/chat/config").is_file():
        raise ChatError("Missing pam-chat profile. Supply --runtime or use --local-only for a private chat.")
    pod = _pod()
    bridge, ingress_port = stack.enter_context(_forward("pod/" + pod, 18451))
    api, pachd_port = stack.enter_context(_forward("service/pachd", 30650, target=1650))
    pipeline, sender, deployment = stack.enter_context(native(root, pachd_port, ingress_port))
    processes = [bridge, api]
    try:
        with closing(http.client.HTTPConnection("localhost", 4000, timeout=3)) as console:
            console.request("GET", "/health")
            with console.getresponse() as response:
                info = json.loads(response.read(4096)) if response.status == 200 else None
                if not isinstance(info, dict) or info.get("status") != "Healthy":
                    raise ChatError("Check the Console forward on port 4000 before starting chat.")
    except (OSError, http.client.HTTPException):
        console_process, _ = stack.enter_context(_forward("service/pachyderm-proxy", 8080, "4000"))
        processes.append(console_process)
    return pipeline, sender, deployment, processes


def _profile(args, stack):
    llama = not args.endpoint and args.model in (None, MODEL)
    qwen = not args.endpoint and args.model == "qwen-local"
    try:
        budget = code_budget(args.code_tokens, local=qwen, llama=llama)
    except ValueError as exc:
        raise ChatError(str(exc)) from None
    if llama:
        root = Path(args.runtime).expanduser() if args.runtime else _DEFAULT_DATA.parent
        proc, endpoint, key = stack.enter_context(_llama(root))
        config = dict(model=MODEL, endpoint=endpoint, local_llama=True, local_qwen=False, key=key, code_tokens=budget)
        return config, "Local · Mac", False, proc
    if qwen:
        proc, endpoint = stack.enter_context(_tunnel())
        config = dict(model="qwen-local", endpoint=endpoint, local_qwen=True, key="", code_tokens=budget)
        return config, "Local · Pachyderm", False, proc
    endpoint = args.endpoint or (_OPENAI if args.model == "gpt-6.3-astra" else None)
    if not endpoint or not args.model or not args.model.isprintable() or len(args.model) > 200:
        raise ChatError("Specify both --endpoint and --model, or omit both for the local pilot.")
    key = os.environ.get("PAM_MODEL_API_KEY", "")
    try:
        ChatModel(endpoint, args.model, api_key=key)
        url = urlsplit(endpoint)
    except ValueError:
        raise ChatError("Invalid provider. Use HTTPS or a literal loopback address without URL credentials or parameters.") from None
    if url.hostname == "api.openai.com" and not key:
        raise ChatError("Set PAM_MODEL_API_KEY for the OpenAI API. The account needs available credits.")
    try:
        remote = not ipaddress.ip_address(url.hostname).is_loopback
    except ValueError:
        remote = True
    config = dict(model=args.model, endpoint=endpoint, local_qwen=False, key=key, code_tokens=budget)
    return config, url.netloc, remote, None


def serve(args):
    try:
        if not 0 <= args.port <= 65535:
            raise ChatError("Use a browser port between 0 and 65535.")
        with ExitStack() as stack:
            config, provider, remote, process = _profile(args, stack)
            root = Path(args.runtime).expanduser() if args.runtime else _DEFAULT_DATA.parent
            pipeline, mirror, deployment, processes = ((None, None, None, []) if args.local_only
                                                       else _connect(root, stack))
            if process:
                processes.append(process)
            chat = stack.enter_context(closing(Chat(
                args.data_dir or root / "chat", config, provider=provider, remote=remote,
                pipeline=pipeline, mirror=mirror, deployment=deployment, live=bool(pipeline))))
            console = bool(pipeline and (config.get("local_llama") or config.get("local_qwen")))
            if console:
                from .chat_commands import connect
                stack.enter_context(connect(mirror, chat))
                url = "http://localhost:4000/project/pam-chat/conversations?new"
            else:
                http = stack.enter_context(ChatHTTP(args.port, chat))
                http.timeout = 0.5
                url = f"{http.origin}/#{http.token}"
            print(f"Model: {config['model']} ({provider})", flush=True)
            print(f"Python agent budget: {config['code_tokens']} tokens", flush=True)
            if pipeline and not console:
                print("Native turns go to pam-chat. Watch http://localhost:4000/project/pam-chat/conversations",
                      flush=True)
            if remote:
                print("Messages and recent history go to this provider. API charges may apply.", flush=True)
            print(("Console chat: " if console else "Private chat link: ") + url +
                  "\nKeep this terminal open. Press Ctrl+C to stop.", flush=True)
            if not args.no_open:
                try:
                    opened = webbrowser.open_new_tab(url)
                except (webbrowser.Error, OSError):
                    opened = False
                if not opened:
                    print("Open the link above in your browser.", flush=True)
            while all(p.poll() is None for p in processes):
                if console:
                    time.sleep(.5)
                else:
                    http.handle_request()
            raise ChatError("A model or pilot connection closed. Restart chat to reconnect.")
    except KeyboardInterrupt:
        return 0
    except ChatError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
            print("Browser port is busy. Omit --port for automatic selection.", file=sys.stderr)
        else:
            print("Cannot start chat. Check the private data directory and model connection.", file=sys.stderr)
    return 2
