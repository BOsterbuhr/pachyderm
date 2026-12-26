"""Loopback-only dispatch tests. Temporary test keys never leave the fixture."""
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pach_harness import dispatch_server as rpc


BINDING = dict(schema=1, tenant="pilot", project="pam-test", dispatch_id="a" * 32,
               attempt_id="b" * 32, input_commit="c" * 32, spec_commit="d" * 32,
               packet_sha256="e" * 64)
RECEIPT = dict(BINDING, reservation_id="f" * 32)
RELEASE = dict(binding=BINDING, receipt=RECEIPT)
CLAIM = dict(binding=BINDING, reservation_id=RECEIPT["reservation_id"], delivery_id="7" * 32)
SETTINGS = dict(tenant="pilot", project="pam-test", worker_sha256="1" * 64, manager_sha256="2" * 64)


class ConfigurationTests(unittest.TestCase):
    def test_scope_and_pins_fail_closed_before_bind(self):
        for change in (dict(project="UPPER"), dict(tenant="a" * 64), dict(tenant="a-"),
                       dict(worker_sha256="2" * 64), dict(manager_sha256="A" * 64),
                       dict(worker_sha256="1" * 63)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                rpc.DispatchServer(("127.0.0.1", 0), Mock(), **(SETTINGS | change))

    def test_main_uses_pod_configuration_and_closes_store(self):
        store = Mock()
        env = {"PAM_" + name.upper(): value for name, value in SETTINGS.items()}
        module = SimpleNamespace(DispatchStore=store)
        with (patch.dict(os.environ, env), patch.object(rpc, "DispatchServer") as server,
              patch.dict(sys.modules, {"pach_harness.dispatch_store": module})):
            rpc.main()
        store.assert_called_once_with("/data/dispatch.sqlite")
        server.assert_called_once_with(("0.0.0.0", 8443), store.return_value, **SETTINGS)
        server.return_value.__enter__.return_value.serve_forever.assert_called_once_with()
        store.return_value.close.assert_called_once_with()


def _certificates(directory):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=15)

    (directory / "fixture.cnf").write_text("""
[req]
distinguished_name=dn
[dn]
[ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
[server]
subjectAltName=IP:127.0.0.1
extendedKeyUsage=serverAuth
authorityKeyIdentifier=keyid
[client]
extendedKeyUsage=clientAuth
authorityKeyIdentifier=keyid
""")
    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    openssl("req", "-config", "fixture.cnf", "-x509", "-days", "1", *key, "-subj", "/CN=ca",
            "-extensions", "ca", "-keyout", "ca.key", "-out", "ca.crt")
    pins = {}
    for serial, name in enumerate(("tls", "manager", "worker", "unknown"), 2):
        kind = "server" if name == "tls" else "client"
        openssl("req", "-config", "fixture.cnf", "-new", *key, "-subj", f"/CN={kind}",
                "-keyout", name + ".key", "-out", "leaf.csr")
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-set_serial", str(serial), "-days", "1", "-out", name + ".crt",
                "-extfile", "fixture.cnf", "-extensions", kind)
        der = ssl.PEM_cert_to_DER_cert((directory / (name + ".crt")).read_text())
        pins[name] = hashlib.sha256(der).hexdigest()
    return dict(SETTINGS, worker_sha256=pins["worker"], manager_sha256=pins["manager"])


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed for ephemeral certificates")
class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.tls = Path(folder.name)
        cls.settings = _certificates(cls.tls)

    def setUp(self):
        self.store = Mock(spec=["register", "bind", "release", "claim", "inspect"])
        self.server = rpc.DispatchServer(("127.0.0.1", 0), self.store,
                                         tls_dir=self.tls, **self.settings)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def request(self, role, operation, value=BINDING, *, headers=None, method="POST"):
        context = ssl.create_default_context(cafile=self.tls / "ca.crt")
        if role:
            context.load_cert_chain(self.tls / (role + ".crt"), self.tls / (role + ".key"))
        conn = http.client.HTTPSConnection(*self.server.server_address, timeout=3, context=context)
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        try:
            conn.putrequest(method, "/v1/" + operation)
            if headers is None:
                headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders(body)
            with conn.getresponse() as response:
                return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_all_routes_forward_exact_arguments(self):
        self.store.register.return_value = RECEIPT
        self.assertEqual(self.request("worker", "register"), (200, RECEIPT))
        self.store.register.assert_called_once_with(BINDING)
        for operation, body, args in (
            ("bind", BINDING, (BINDING,)),
            ("release", RELEASE, (BINDING, RECEIPT)),
            ("claim", CLAIM, (BINDING, CLAIM["reservation_id"], CLAIM["delivery_id"])),
            ("inspect", BINDING, (BINDING,)),
        ):
            method = getattr(self.store, operation)
            method.return_value = {"operation": operation}
            self.assertEqual(self.request("manager", operation, body), (200, method.return_value))
            method.assert_called_once_with(*args)

    def test_claim_requires_exact_binding_reservation_and_delivery(self):
        for bad in (BINDING, RELEASE, None, dict(CLAIM, extra=True),
                    dict(CLAIM, binding=dict(BINDING, tenant="other")),
                    dict(CLAIM, binding=dict(BINDING, schema=True))):
            self.assertEqual(self.request("manager", "claim", bad)[0], 400)
        for key in ("reservation_id", "delivery_id"):
            missing = CLAIM.copy()
            del missing[key]
            self.assertEqual(self.request("manager", "claim", missing)[0], 400)
            for bad in ("a" * 31, "a" * 33, "F" * 32, "g" * 32, None):
                self.assertEqual(self.request("manager", "claim", CLAIM | {key: bad})[0], 400)
        self.assertEqual(self.request("worker", "claim", CLAIM)[0], 403)
        self.store.claim.assert_not_called()

    def test_required_certificate_and_exact_role_even_under_same_ca(self):
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            self.request(None, "register")
        for operation in ("bind", "inspect", "claim", "release", "register"):
            wrong = "manager" if operation == "register" else "worker"
            for role in (wrong, "unknown"):
                self.assertEqual(self.request(role, operation)[0], 403)
        self.assertEqual(self.request("manager", "bind?admin")[0], 404)
        self.assertNotEqual(self.request("worker", "register", method="GET")[0], 200)
        self.assertFalse(self.store.mock_calls)

    def test_strict_json_and_exact_scope(self):
        for bad in (b'{"schema":1,' + json.dumps(BINDING).encode()[1:], b'{"schema":NaN}',
                    b'\xff', b'[' * 2000, [], None, dict(BINDING, extra=True),
                    dict(BINDING, schema=True), dict(BINDING, schema=1.0),
                    dict(BINDING, tenant="other"), dict(BINDING, project="other"),
                    dict(BINDING, input_commit="a" * 33), dict(BINDING, spec_commit="A" * 32),
                    dict(BINDING, dispatch_id=None), dict(BINDING, attempt_id=[]),
                    dict(BINDING, packet_sha256="d" * 63)):
            self.assertEqual(self.request("worker", "register", bad)[0], 400)
        for bad in (BINDING, dict(RELEASE, extra=1), dict(RELEASE, receipt=None),
                    dict(RELEASE, receipt=dict(RECEIPT, schema=True)),
                    dict(RELEASE, receipt=dict(RECEIPT, extra="oops")),
                    dict(RELEASE, receipt=dict(RECEIPT, reservation_id="invalid")),
                    dict(RELEASE, receipt=dict(RECEIPT, attempt_id="9" * 32))):
            self.assertEqual(self.request("manager", "release", bad)[0], 400)
        self.assertFalse(self.store.mock_calls)

    def test_body_bounds_and_unambiguous_framing(self):
        body = json.dumps(BINDING).encode()
        length = ("Content-Length", str(len(body)))
        mime = ("Content-Type", "application/json")
        for headers, code in (([mime], 400), ([length], 415), ([mime, length, length], 400),
                              ([mime, length, ("Transfer-Encoding", "chunked")], 400),
                              ([mime, ("Content-Length", "16385")], 413)):
            self.assertEqual(self.request("worker", "register", body, headers=headers)[0], code)
        self.assertFalse(self.store.mock_calls)

    def test_store_failures_are_redacted(self):
        with patch("sys.stderr", new_callable=io.StringIO) as logs:
            for error, code in ((ValueError, 409), (RuntimeError, 500)):
                self.store.register.side_effect = error("private details")
                status, data = self.request("worker", "register")
                self.assertEqual(status, code)
                self.assertNotIn("private details", str(data))
            self.assertNotIn("private details", logs.getvalue())

    def test_idle_tcp_client_times_out_before_tls(self):
        with (patch.object(rpc, "_TIMEOUT", 0.25),
              socket.create_connection(self.server.server_address, timeout=2) as idle):
            self.assertEqual(idle.recv(1), b"")
        self.store.register.return_value = RECEIPT
        self.assertEqual(self.request("worker", "register"), (200, RECEIPT))
