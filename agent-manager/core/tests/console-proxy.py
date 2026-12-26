"""Verify a trusted, locally built Console handler with two existing native sessions."""
import argparse
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness"))
from pach_harness import dispatch_demo, local_login, native_pilot, view_service

PROJECT = "pam-tree-59958b9891"
CURSOR = "X-Pach-Review-Cursor"
AFTER = "X-Pach-Review-After"
SERVICE = """
const app = require('express')();
app.use('/agent-manager', require('./src/handlers/handleAgentReview').agentReview);
const server = app.listen(0, '127.0.0.1', () => console.log(server.address().port));
"""


def _cursor(view, count):
    # Preserve event key order and UTF-8 like JSON.stringify in the handler.
    prefix = [view["project"], view["run_id"], view["events"][:count]]
    digest = sha256(json.dumps(prefix, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"v1.{count}.{digest}"


def _browser_polls(view, resume, deny, receive, send):
    # Simulate a shorter first page from the closed fixture. Every follow-up
    # comes from the authenticated handler. The browser has no session or port.
    current = _cursor(view, 26)
    prefix = _cursor(view, 12)
    for index, cursor in enumerate(("", prefix, current, current), start=1):
        if receive() != {"poll": index, "cursor": cursor}:
            raise RuntimeError("unexpected browser request")
        headers = {"Cache-Control": "private, no-store"}
        if index == 1:
            payload = dict(view, events=view["events"][:12], version=12)
            headers.update({CURSOR: prefix, AFTER: "0"})
        elif index in (2, 3):
            offset = 12 if index == 2 else 26
            payload = resume(cursor, offset)
            headers.update({CURSOR: current, AFTER: str(offset)})
        else:
            deny(cursor)
            payload = None
        reply = (dict(status=200, headers=headers, json=payload) if payload is not None
                 else dict(status=403, headers=headers, body=""))
        send(reply)


def _browser(frontend, view, resume, deny):
    program = Path(__file__).resolve().with_name("review-resume.cjs")
    with TemporaryDirectory() as tmp:
        env = {k: os.environ[k] for k in ("PATH", "NODE_PATH") if k in os.environ}
        env.update(HOME=tmp, TMPDIR=tmp)
        module = subprocess.check_output([shutil.which("node"), str(program), str(frontend)],
                                         cwd=tmp, env=env, timeout=30, stderr=subprocess.DEVNULL, text=True)
        library = Path(module).resolve(strict=True)
        if (library.name != "playwright-core"
                or json.loads((library / "package.json").read_text())["version"] != "1.56.1"):
            raise RuntimeError("expected playwright-core 1.56.1")
        # Bind only test code and dependencies. No project checkout, sessions,
        # service socket, TLS material, user profile or network in Chromium.
        command = [shutil.which("docker"), "--context", "desktop-linux", "run", "--pull=never",
                   "--rm", "-i", "--network=none",
                   "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt",
                   "no-new-privileges", "--user", "pwuser", "-e", "HOME=/tmp", "-w", "/test",
                   "-v", f"{library}:/test/node_modules/playwright-core:ro",
                   "-v", f"{program}:/test/review-resume.cjs:ro",
                   "-v", f"{tmp}/review.js:/test/review.js:ro",
                   "mcr.microsoft.com/playwright:v1.56.1-noble", "node", "review-resume.cjs"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                def receive():
                    if not select.select([proc.stdout], [], [], 35)[0]:
                        raise RuntimeError("browser timeout")
                    line = proc.stdout.readline(512)
                    for phase in ("build", "launch", "initial", "selection", "suffix", "unchanged",
                                  "details", "revocation", "denial", "clearing", "network"):
                        if line == f"failed-{phase}\n".encode():
                            print("Browser check failed during " + phase, file=sys.stderr)
                            raise RuntimeError("browser verification failed")
                    return line

                def send(reply):
                    proc.stdin.write(json.dumps(reply).encode() + b"\n")
                    proc.stdin.flush()

                _browser_polls(view, resume, deny, lambda: json.loads(receive()), send)
                if receive() != b"verified\n":
                    raise RuntimeError("missing browser result")
                proc.stdin.close()
                if proc.wait(timeout=8):
                    raise RuntimeError("browser did not exit cleanly")
            finally:
                if proc.poll() is None:
                    proc.kill()


def _exercise(port, sessions, revoke, *, require_resume=False, frontend=None):
    if frontend is not None and not require_resume:
        raise ValueError("browser requires resume checks")

    def get(name, expected, cursor=None):
        headers = {"authn-token": sessions[name]} if name else {}
        if cursor is not None:
            headers[CURSOR] = cursor
        with closing(HTTPConnection("127.0.0.1", port, timeout=18)) as conn:
            conn.request("GET", "/agent-manager/v1/reviews/" + PROJECT, headers=headers)
            with conn.getresponse() as response:
                body = response.read(1048577)
                current, after = response.getheader(CURSOR), response.getheader(AFTER)
                if (response.status != expected or len(body) > 1048576
                        or response.getheader("Cache-Control") != "private, no-store"
                        or any(t.encode() in body for t in sessions.values())
                        or (expected != 200 and body)
                        or (require_resume and expected != 200 and (current is not None or after is not None))):
                    raise RuntimeError("unexpected Console response " + str(response.status))
                if expected == 200:
                    return json.loads(body), current, after

    get(None, 403)
    get("peer", 403)
    view, current, after = get("reviewer", 200)
    counts = [len(view[k]) for k in ("agents", "events", "jobs", "artifacts")]
    if (counts != [6, 26, 3, 6] or view["project"] != PROJECT
            or view["target_effect"] != "unknown"
            or any("content" in f for f in view["artifacts"])):
        raise RuntimeError("unexpected Console snapshot")
    if require_resume:
        if (after != "0" or type(view["version"]) is not int or view["version"] != 26
                or not isinstance(view["run_id"], str) or not view["run_id"]
                or [e["seq"] for e in view["events"]] != list(range(1, 27))
                or current != _cursor(view, 26)):
            raise RuntimeError("unexpected initial Console cursor")

        def resume(cursor, start):
            delta, end, offset = get("reviewer", 200, cursor)
            if end != current or offset != str(start) or not isinstance(delta["events"], list):
                raise RuntimeError("unexpected Console resume headers or events")
            rebuilt = dict(delta, events=view["events"][:start] + delta["events"])
            if json.dumps(rebuilt, sort_keys=True) != json.dumps(view, sort_keys=True):
                raise RuntimeError("Console resume changed the review")
            return delta

        resume(current, 26)
        prefix = _cursor(view, 12)
        resume(prefix, 12)
        # Well-formed and in range, but the digest no longer matches.
        resume(prefix[:-1] + ("0" if prefix[-1] != "0" else "1"), 0)
        get("reviewer", 404, prefix[:-1])
        get(None, 403, current)
        get("peer", 403, current)

    if frontend is not None:
        def deny(cursor):
            revoke()
            get("reviewer", 403, cursor)

        _browser(frontend, view, resume, deny)
    else:
        revoke()
        if require_resume:
            get("reviewer", 403, current)
    get("reviewer", 403)


def probe(runtime, backend, *, require_resume=False, frontend=None):
    # The backend only receives its own ephemeral certificate, plus one
    # short-lived native user session on each authenticated request.
    pin = native_pilot._private(runtime / "native/cluster.json")
    sessions = {}
    for name in ("reviewer", "peer"):
        sessions[name] = local_login._session(runtime / "bin/pachctl", pin["deployment_id"],
                                              runtime / "native" / (name + "-session.json"),
                                              name + "@pam.local")
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        pins = dispatch_demo.certificates(root, PROJECT, principals={
            "proxy": ("synthetic", PROJECT, "observer")})
        policy = root / "policy.json"
        policy.write_text(json.dumps(dict(schema=1, principals=[dict(
            role="observer", tenant="synthetic", project=PROJECT, sha256=pins["proxy"])])))
        policy.chmod(0o600)
        with view_service.ViewServer(0, runtime, tls_dir=root / "service", identity_policy=policy,
                                     reviewer_cert=root / "proxy/tls.crt", console_proxy=True) as server:
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            env = dict(REACT_APP_RUNTIME_AGENT_REVIEW="true", PAM_REVIEW_PROJECT=PROJECT,
                       PAM_REVIEW_PORT=str(server.server_port), PAM_REVIEW_TLS_DIR=str(root / "proxy"),
                       HOME=tmp, NODE_ENV="test")
            try:
                with subprocess.Popen([shutil.which("node"), "-r", "ts-node/register/transpile-only",
                                       "-e", SERVICE], cwd=backend, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                    try:
                        if not select.select([proc.stdout], [], [], 10)[0]:
                            raise RuntimeError("backend did not start")
                        port = int(proc.stdout.readline())

                        def revoke():
                            policy.write_text('{"schema":1,"principals":[]}')

                        _exercise(port, sessions, revoke, require_resume=require_resume, frontend=frontend)
                        if frontend is not None:
                            print("Chromium verified selection, search, ordered replay and removal after denial")
                        if require_resume:
                            print("Console resume verified, empty replay, prefix replay, reset and denials")
                        print("Console proxy verified, six agents, 26 events, three jobs, six files")
                        print("Missing session, other user and revoked certificate denied")
                    finally:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
            finally:
                server.shutdown()
                thread.join(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--backend", type=Path, required=True, help="Trusted local console/backend checkout")
    parser.add_argument("--require-resume", action="store_true",
                        help="Require verified cursor replay, reset and denial behavior")
    parser.add_argument("--browser-frontend", type=Path,
                        help="Exercise a trusted local console/frontend with Chromium and --require-resume")
    os.umask(0o077)
    args = parser.parse_args()
    if args.browser_frontend and not args.require_resume:
        parser.error("--browser-frontend requires --require-resume")
    try:
        probe(args.runtime.resolve(strict=True), args.backend.resolve(strict=True),
              require_resume=args.require_resume,
              frontend=args.browser_frontend.resolve(strict=True) if args.browser_frontend else None)
    except Exception:
        # Do not surface backend output, credentials, references or response data.
        raise SystemExit("Console proxy verification failed") from None
