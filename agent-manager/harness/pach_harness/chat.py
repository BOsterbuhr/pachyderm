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
from urllib.parse import urlsplit
import webbrowser

from .chat_server import ChatHTTP
from .chat_store import Chat, ChatError
from .models import ChatModel


_PILOT = ["kubectl", "--context", "docker-desktop", "--namespace", "pam-e237-pilot"]
_DEFAULT_DATA = Path(__file__).resolve().parents[2] / ".runtime" / "chat"
_OPENAI = "https://api.openai.com/v1/chat/completions"


def _pod():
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
                     '{.spec.containers[?(@.name=="model")].image}{" "}'
                     '{.status.containerStatuses[?(@.name=="model")].ready}{"\\n"}{end}')
    except (OSError, subprocess.SubprocessError):
        raise ChatError("Check kubectl and the docker-desktop pilot, or supply --model and --endpoint.") from None
    match = re.fullmatch(r"(console-[a-z0-9-]+) pam-studio-model:qwen25-05b true", result)
    if not match:
        raise ChatError("Start the Agents Console deployment with its local Qwen model, or specify --endpoint and --model.")
    return match[1]


@contextmanager
def _tunnel():
    """Own only this process and the dynamic loopback port allocated by kubectl."""
    cmd = [*_PILOT, "port-forward", "--address=127.0.0.1", "pod/" + _pod(), ":18450"]
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    reader = None
    try:
        if not select.select([process.stdout], [], [], 12)[0]:
            raise ChatError("Timed out connecting to the local Qwen pod.")
        line = process.stdout.readline(256)
        match = re.fullmatch(rb"Forwarding from 127\.0\.0\.1:(\d+) -> 18450", line.strip())
        if not match:
            raise ChatError("Could not forward the model port. Check that the Console pod is ready.")
        port = int(match[1])
        # Drain kubectl's per-connection notices, without retaining requests or diagnostics.
        def drain():
            for _ in process.stdout:
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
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


def _profile(args, stack):
    if not args.endpoint and args.model in (None, "qwen-local"):
        proc, endpoint = stack.enter_context(_tunnel())
        return dict(model="qwen-local", endpoint=endpoint, local_qwen=True, key=""), "Local · Pachyderm", False, proc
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
    return dict(model=args.model, endpoint=endpoint, local_qwen=False, key=key), url.netloc, remote, None


def serve(args):
    try:
        if not 0 <= args.port <= 65535:
            raise ChatError("Use a browser port between 0 and 65535.")
        with ExitStack() as stack:
            config, provider, remote, process = _profile(args, stack)
            chat = stack.enter_context(closing(Chat(args.data_dir or _DEFAULT_DATA, config,
                                                   provider=provider, remote=remote)))
            http = stack.enter_context(ChatHTTP(args.port, chat))
            http.timeout = 0.5
            url = f"{http.origin}/#{http.token}"
            print(f"Model: {config['model']} ({provider})", flush=True)
            if remote:
                print("Messages and recent history go to this provider. API charges may apply.", flush=True)
            print(f"Private chat link: {url}\nKeep this terminal open. Press Ctrl+C to stop.", flush=True)
            if not args.no_open:
                try:
                    opened = webbrowser.open_new_tab(url)
                except (webbrowser.Error, OSError):
                    opened = False
                if not opened:
                    print("Open the private link above in your browser.", flush=True)
            while process is None or process.poll() is None:
                http.handle_request()
            raise ChatError("The model connection closed. Restart chat to reconnect to the current Console pod.")
    except KeyboardInterrupt:
        return 0
    except ChatError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
            print("Browser port is busy. Omit --port for automatic selection.", file=sys.stderr)
        else:
            print("Cannot start chat. Check the private data directory and model connection.", file=sys.stderr)
    return 2
