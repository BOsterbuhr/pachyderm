"""Verify a trusted, locally built Console handler with two existing native sessions."""
import argparse
from contextlib import closing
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
SERVICE = """
const app = require('express')();
app.use('/agent-manager', require('./src/handlers/handleAgentReview').agentReview);
const server = app.listen(0, '127.0.0.1', () => console.log(server.address().port));
"""


def probe(runtime, backend):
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

                        def get(name, expected):
                            with closing(HTTPConnection("127.0.0.1", port, timeout=18)) as conn:
                                headers = {"authn-token": sessions[name]} if name else {}
                                conn.request("GET", "/agent-manager/v1/reviews/" + PROJECT, headers=headers)
                                with conn.getresponse() as response:
                                    body = response.read(1048577)
                                    if (response.status != expected or len(body) > 1048576
                                            or response.getheader("Cache-Control") != "private, no-store"
                                            or any(t.encode() in body for t in sessions.values())
                                            or (expected != 200 and body)):
                                        raise RuntimeError("unexpected Console response " + str(response.status))
                                    if expected == 200:
                                        return json.loads(body)

                        get(None, 403)
                        get("peer", 403)
                        view = get("reviewer", 200)
                        counts = [len(view[k]) for k in ("agents", "events", "jobs", "artifacts")]
                        if (counts != [6, 26, 3, 6] or view["project"] != PROJECT
                                or view["target_effect"] != "unknown"
                                or any("content" in f for f in view["artifacts"])):
                            raise RuntimeError("unexpected Console snapshot")
                        policy.write_text('{"schema":1,"principals":[]}')
                        get("reviewer", 403)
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
    os.umask(0o077)
    args = parser.parse_args()
    probe(args.runtime.resolve(strict=True), args.backend.resolve(strict=True))
