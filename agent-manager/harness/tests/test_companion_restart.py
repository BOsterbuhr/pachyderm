"""Exercise the packaged client and server as different processes across restarts."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from pach_harness.native_identity import Principal
from pach_harness.run_control import RunControl

if __package__:
    from .test_dispatch_server import _certificates, _pin
else:
    from test_dispatch_server import _certificates, _pin


ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, "-B", "-S", "-W", "error", "-m"]


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for temporary certificates")
class CompanionRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = self.tmp / "policy.json"
        self.db = self.tmp / "manager.db"
        roles = ("manager", "observer")
        _certificates(self.tmp, {r: [f"spiffe://pam.local/pilot/review/{r}"] for r in roles})
        self.grants = []
        for role in roles:
            directory = self.tmp / role
            directory.mkdir(mode=0o700)
            for src, dst in (("ca.crt", "ca.crt"), (role + ".crt", "tls.crt"), (role + ".key", "tls.key")):
                shutil.copyfile(self.tmp / src, directory / dst)
            self.grants.append(dict(sha256=_pin(self.tmp, role), role=role, tenant="pilot", project="review"))
        self.policy.write_text(json.dumps(dict(schema=1, principals=self.grants)))

    @contextmanager
    def server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = sock.getsockname()
        self.endpoint = f"https://127.0.0.1:{addr[1]}"
        command = PYTHON + ["pach_harness.companion_server", "--endpoint", self.endpoint,
                            "--identity-policy", self.policy, "--tls-dir", self.tmp, "--database", self.db]
        with subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL) as server:
            try:
                until = time.monotonic() + 10
                while True:
                    self.assertIsNone(server.poll(), "server startup failed")
                    try:
                        with socket.create_connection(addr, timeout=0.2):
                            break
                    except OSError:
                        self.assertLess(time.monotonic(), until, "listener never became ready")
                        time.sleep(0.05)
                yield
            finally:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                        self.fail("listener did not stop")

    def client(self, role, *args, denied=False):
        command = PYTHON + ["pach_harness.companion", "--endpoint", self.endpoint,
                            "--tls-dir", self.tmp / role, "--tenant", "pilot", "--project", "review", *args]
        process = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=15)
        if denied:
            self.assertEqual((process.returncode, process.stdout), (2, b""))
            self.assertIn(b"Access denied", process.stderr)
            return
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_restart_before_retry_and_export(self):
        revision = sha256((ROOT.parent / "api/openapi.yaml").read_bytes()).hexdigest()
        args = ["--revision", revision, "--budget", "6", "--goal", "Check capacity"]
        report = self.tmp / "export.json"
        with self.server():
            row = self.client("manager", "submit", "--key", "run-a", *args)
            run = row["run_id"]
            self.assertEqual(self.client("observer", "inspect", run), row)
            self.client("observer", "suspend", run, denied=True)
            self.assertEqual(self.client("observer", "export", run, "--output", report)["status"], "pending")
            self.assertFalse(report.exists())
        with self.server():
            self.assertEqual(self.client("manager", "submit", "--key", "run-a", *args), row)
            other = self.client("manager", "submit", "--key", "run-b", *args)["run_id"]
            self.assertEqual(self.client("manager", "suspend", other)["state"], "suspended")
            # Synthetic receipt from a trusted local controller, separate from the network clients.
            owner = Principal(self.grants[0]["sha256"], "pilot", "review", "manager", "robot:manager")
            db = RunControl(self.db)
            digest = sha256(b"simulated capacity check").hexdigest()
            attempt = db.attempt(owner, run, "finish", "complete", digest)["attempt_id"]
            generation = db.claim(owner, run, attempt, "worker")
            db.publish(owner, run, attempt, "worker", generation, sha256(b"HOLD").hexdigest())
        with self.server():
            self.assertEqual(self.client("observer", "inspect", other)["state"], "suspended")
            export = self.client("observer", "export", run, "--output", report)
            self.assertEqual(json.loads(report.read_bytes()), export)
            self.assertEqual((export["status"], export["integrity"], export["target_effect"]),
                             ("ready", "unsigned", "unknown"))
            self.assertEqual(export["remaining"], 5)
            self.policy.write_text(json.dumps(dict(schema=1, principals=self.grants[:1])))
            self.client("observer", "inspect", run, denied=True)
            self.assertEqual(self.client("manager", "inspect", run)["state"], "completed")
