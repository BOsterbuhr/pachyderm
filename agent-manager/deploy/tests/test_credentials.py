"""Check generated TLS identities, role separation, publisher pinning and client transport."""
from hashlib import sha256
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "harness"))
from pach_harness.platform_config import Settings
from pach_harness.platform_link import link

HOST = "alpha.team.svc.cluster.local"
ADDRESS = "grpc://pachd.data.svc.cluster.local:30650"
NAME = "native/platform/manager"


class Credentials(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.token = self.base / "token"
        self.token.write_text("f" * 32 + "\n")
        self.token.chmod(0o600)
        self.root = self.base / "private test"

    def generate(self, *extra, success=True):
        p = subprocess.run([sys.executable, "-B", "-S", str(ROOT / "deploy/credentials.py"),
                            "--out", str(self.root), "--manager-host", HOST, "--project", "reports",
                            "--address", ADDRESS, "--token-file", str(self.token),
                            "--deployment-id", "test-1", *extra], text=True, capture_output=True, timeout=30)
        self.assertEqual(p.returncode == 0, success, p.stderr)
        self.assertNotIn(self.token.read_text().strip(), p.stdout + p.stderr)

    def test_fresh_identities_and_password_rotation(self):
        self.generate()
        manager = self.root / "manager"
        worker = self.root / "worker"
        client = self.root / "client" / NAME
        files = {"tls.crt", "ca.crt", "tls.key"}
        for where, required in ((manager, files | {"password", "config", "pins"}),
                                (worker, files), (client, files | {"port"})):
            self.assertEqual({p.name for p in where.iterdir()}, required)
            for path in where.iterdir():
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual((client / "port").read_text().strip(), "18082")
        self.assertFalse(list(self.root.rglob("ca.key")))
        pins = json.loads((manager / "pins").read_text())
        self.assertNotEqual(pins["worker"], pins["manager"])
        for role, folder in (("worker", worker), ("manager", client)):
            cert = ssl.PEM_cert_to_DER_cert((folder / "tls.crt").read_text())
            self.assertEqual(sha256(cert).hexdigest(), pins[role])
            self.handshake(manager, folder, "127.0.0.1" if role == "manager" else HOST)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.handshake(manager, worker, "other.team.svc.cluster.local")
        settings = Settings(portable=True, deployment="test-1", project="reports", address=ADDRESS)
        publisher = settings.publisher((manager / "config").read_bytes())
        self.assertEqual(publisher["v2"]["contexts"]["pam"]["session_token"], "f" * 32)
        password = manager / "password"
        old = password.read_bytes()
        self.generate(success=False)
        self.root = self.base / "rotation"
        self.generate("--database-password-file", str(password), "--address", ADDRESS.replace("grpc:", "grpcs:"),
                      "--server-ca", str(manager / "ca.crt"), "--project", "a" * 17)
        self.assertEqual((self.root / "manager/password").read_bytes(), old)
        self.assertNotEqual(json.loads((self.root / "manager/pins").read_text()), pins)

    def handshake(self, manager, client, hostname):
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.minimum_version = ssl.TLSVersion.TLSv1_3
        server.verify_mode = ssl.CERT_REQUIRED
        server.load_verify_locations(manager / "ca.crt")
        server.load_cert_chain(manager / "tls.crt", manager / "tls.key")
        ctx = ssl.create_default_context(cafile=str(client / "ca.crt"))
        ctx.load_cert_chain(client / "tls.crt", client / "tls.key")
        a, b = ssl.MemoryBIO(), ssl.MemoryBIO()
        peer = server.wrap_bio(a, b, server_side=True)
        local = ctx.wrap_bio(b, a, server_hostname=hostname)
        for _ in range(5):
            for connection in (local, peer):
                try:
                    connection.do_handshake()
                except ssl.SSLWantReadError:
                    pass
            if peer.version() and local.version():
                self.assertTrue(peer.getpeercert())
                return
        self.fail("mTLS handshake did not complete")

    def test_invalid_target_or_credentials_never_create_output(self):
        for field, value in [("--manager-host", "bad\nname"), ("--project", "a" * 18),
                             ("--client-port", "65536"), ("--address", "grpc://wrong:123/project")]:
            self.generate(field, value, success=False)
        self.token.chmod(0o644)
        self.generate(success=False)
        self.assertFalse(self.root.exists())

    def test_codex_profile_and_worker_routes(self):
        self.generate("--client-port", "18123")
        client = self.root / "client"
        (client / "native/platform/worker").symlink_to(self.root / "worker", target_is_directory=True)
        stub = self.base / "codex"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        stub.chmod(0o700)
        command = [str(ROOT / "pamcodex"), "--manager", "mcp", "list"]
        env = dict(os.environ, PATH=str(self.base) + os.pathsep + os.environ["PATH"],
                   PAM_CLIENT_PROFILE=str(client))
        args = subprocess.check_output(command, text=True, env=env, cwd=self.base).splitlines()
        setting, = [s for s in args if s.startswith("mcp_servers.pachyderm.args=")]
        self.assertEqual(json.loads(setting.split("=", 1)[1]), ["pachctl", "--manager", "--runtime", str(client)])
        self.assertEqual(args[-2:], ["mcp", "list"])
        with patch.dict(os.environ, {"PAM_PORTABLE": "true", "PAM_MANAGER_HOST": HOST}, clear=True), \
                patch("pach_harness.platform_link.HTTPSConnection") as conn, \
                patch("pach_harness.platform_link._forward", side_effect=AssertionError):
            reply = conn.return_value.getresponse.return_value
            reply.status, reply.read.return_value = 200, b"{}"
            for role, address in (("manager", ("127.0.0.1", 18123)), ("worker", (HOST, 8082))):
                with link(client, role) as request:
                    self.assertEqual(request("/test", {}), {})
                    self.assertEqual(conn.call_args.args, address)
            (client / NAME / "port").write_text("0")
            with self.assertRaises(OSError), link(client, "manager"):
                self.fail()
            os.environ["PAM_MANAGER_PORT"] = "18082"
            with self.assertRaises(OSError), link(client, "worker"):
                self.fail()
        (client / NAME / "port").unlink()
        failed = subprocess.run(command, env=env, cwd=self.base, capture_output=True, timeout=5)
        self.assertEqual(failed.returncode, 2)
