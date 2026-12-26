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
from pach_harness.dispatch_store import DispatchStore


BINDING = dict(schema=1, tenant="pilot", project="pam-test", dispatch_id="a" * 32,
               attempt_id="b" * 32, input_commit="c" * 32, spec_commit="d" * 32,
               packet_sha256="e" * 64)
RECEIPT = dict(BINDING, reservation_id="f" * 32)
RELEASE = dict(binding=BINDING, receipt=RECEIPT)
CLAIM = dict(binding=BINDING, reservation_id=RECEIPT["reservation_id"], delivery_id="7" * 32)
EXECUTION = dict(delivery_id=CLAIM["delivery_id"], sandbox_id="sandbox-test", deleted=True,
                 policy_sha256="9" * 64, result=dict(decision="HOLD", shortfall_m=100))
COMPLETE = dict(CLAIM, execution=EXECUTION)
SETTINGS = dict(tenant="pilot", project="pam-test", worker_sha256="1" * 64, manager_sha256="2" * 64)


class ConfigurationTests(unittest.TestCase):
    def test_main_pins_ledger_and_starts_without_legacy_environment(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "policy.json"
        path.write_text(json.dumps(dict(schema=1, principals=[])))
        for flag in ("0", "1"):
            env = dict(PAM_IDENTITY_POLICY=str(path), PAM_LEDGER_ID="a" * 32, PAM_LEDGER_INIT=flag)
            store = Mock()
            with (self.subTest(flag=flag), patch.dict(os.environ, env, clear=True),
                  patch.object(rpc, "DispatchServer") as server,
                  patch("pach_harness.dispatch_store.DispatchStore", store)):
                rpc.main()
                store.assert_called_once_with("/data/dispatch.sqlite", ledger_id="a" * 32,
                                              initialize=flag == "1")
                server.assert_called_once_with(("0.0.0.0", 8443), store.return_value,
                                               identity_policy=str(path))
                store.return_value.close.assert_called_once_with()

    def test_main_refuses_missing_or_malformed_ledger_and_policy_before_initializing(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "policy.json"
        path.write_text(json.dumps(dict(schema=1, principals=[])))
        env = dict(PAM_IDENTITY_POLICY=str(path), PAM_LEDGER_ID="a" * 32, PAM_LEDGER_INIT="1")
        with patch("pach_harness.dispatch_store.DispatchStore") as store:
            for key, wrong in {"PAM_IDENTITY_POLICY": (None, "", "relative"),
                               "PAM_LEDGER_ID": (None, "", "a" * 31, "A" * 32, "a" * 33),
                               "PAM_LEDGER_INIT": (None, "", "true", "01", "2")}.items():
                for value in wrong:
                    invalid = dict(env)
                    if value is None:
                        del invalid[key]
                    else:
                        invalid[key] = value
                    with (self.subTest(key=key, value=value), patch.dict(os.environ, invalid, clear=True),
                          self.assertRaises((KeyError, ValueError))):
                        rpc.main()
            path.write_text("")
            with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                rpc.main()
            path.unlink()
            with patch.dict(os.environ, env, clear=True), self.assertRaises(FileNotFoundError):
                rpc.main()
            store.assert_not_called()

    def test_policy_requires_an_absolute_path_and_no_legacy_configuration(self):
        for options in ({"identity_policy": "policy.json"}, {"identity_policy": ""},
                        dict(SETTINGS, identity_policy="/policy.json")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                rpc.DispatchServer(("127.0.0.1", 0), Mock(), **options)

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


def _pin(directory, name):
    der = ssl.PEM_cert_to_DER_cert((directory / (name + ".crt")).read_text())
    return hashlib.sha256(der).hexdigest()


def _certificates(directory, uris=None):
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
    uris = uris or {}
    for serial, name in enumerate(dict.fromkeys(["tls", "manager", "worker", "unknown", *uris]), 2):
        kind = "server" if name == "tls" else "client"
        if name in uris:
            kind = name
            with (directory / "fixture.cnf").open("a") as config:
                config.write(f"[{name}]\nextendedKeyUsage=clientAuth\nauthorityKeyIdentifier=keyid\n")
                config.write("subjectAltName=" + ",".join("URI:" + u for u in uris[name]) + "\n")
        openssl("req", "-config", "fixture.cnf", "-new", *key, "-subj", f"/CN={kind}",
                "-keyout", name + ".key", "-out", "leaf.csr")
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-set_serial", str(serial), "-days", "1", "-out", name + ".crt",
                "-extfile", "fixture.cnf", "-extensions", kind)
    return dict(SETTINGS, worker_sha256=_pin(directory, "worker"),
                manager_sha256=_pin(directory, "manager"))


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed for ephemeral certificates")
class DispatchFixture(unittest.TestCase):
    uris = None

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.tls = Path(folder.name)
        cls.settings = _certificates(cls.tls, cls.uris)

    def setUp(self):
        self.store = Mock(spec=["register", "bind", "release", "claim", "complete", "inspect"])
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


class DispatchTests(DispatchFixture):
    def test_all_routes_forward_exact_arguments(self):
        self.store.register.return_value = RECEIPT
        self.assertEqual(self.request("worker", "register"), (200, RECEIPT))
        self.store.register.assert_called_once_with(BINDING)
        for operation, body, args in (
            ("bind", BINDING, (BINDING,)),
            ("release", RELEASE, (BINDING, RECEIPT)),
            ("claim", CLAIM, (BINDING, CLAIM["reservation_id"], CLAIM["delivery_id"])),
            ("complete", COMPLETE, (BINDING, CLAIM["reservation_id"], CLAIM["delivery_id"], EXECUTION)),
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
        for operation in ("bind", "inspect", "claim", "complete", "release", "register"):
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


class PolicyTests(DispatchFixture):
    uris = {
        "manager": ["spiffe://pam.local/pilot/pam-test/manager"],
        "worker": ["spiffe://pam.local/pilot/pam-test/worker"],
        "observer": ["spiffe://pam.local/pilot/pam-test/observer"],
        "second": ["spiffe://pam.local/other/pam-two/manager"],
        "ambiguous": ["spiffe://pam.local/pilot/pam-test/observer",
                      "spiffe://pam.local/pilot/pam-test/manager"],
    }

    def principal(self, role, name=None, tenant="pilot", project="pam-test"):
        return dict(sha256=_pin(self.tls, name or role), role=role, tenant=tenant, project=project)

    def write_policy(self, principals):
        self.policy.write_text(json.dumps(dict(schema=1, principals=principals)))

    def setUp(self):
        self.policy = self.tls / "policy.json"
        self.allowed = [self.principal(r) for r in ("manager", "worker", "observer")]
        self.allowed.append(self.principal("manager", "second", "other", "pam-two"))
        self.write_policy(self.allowed)
        self.settings = dict(identity_policy=self.policy)
        super().setUp()

    def test_two_tenants_cannot_select_each_others_scope(self):
        store = self.server.store = DispatchStore(":memory:")
        self.addCleanup(store.close)
        other = dict(BINDING, tenant="other", project="pam-two")
        self.assertEqual(self.request("manager", "bind"), (200, {"state": "bound"}))
        self.assertEqual(self.request("second", "bind", other), (200, {"state": "bound"}))
        status, receipt = self.request("worker", "register")
        self.assertEqual(status, 200)
        self.assertEqual(self.request("observer", "inspect")[1]["receipt"], receipt)
        self.assertEqual(self.request("second", "inspect", other)[1]["state"], "bound")
        for foreign in (other, dict(BINDING, tenant="other"), dict(BINDING, project="pam-two")):
            for client, operation in (("observer", "inspect"), ("manager", "bind"),
                                      ("manager", "inspect"), ("worker", "register")):
                self.assertEqual(self.request(client, operation, foreign)[0], 403)
            self.assertEqual(self.request("manager", "claim", dict(CLAIM, binding=foreign))[0], 403)
        self.assertEqual(self.request("second", "inspect", BINDING)[0], 403)
        mixed = dict(RELEASE, receipt=dict(receipt, project="pam-two"))
        self.assertEqual(self.request("manager", "release", mixed)[0], 403)
        status, released = self.request("manager", "release", dict(RELEASE, receipt=receipt))
        self.assertEqual(status, 200)
        claim = dict(CLAIM, reservation_id=receipt["reservation_id"], delivery_id=released["delivery_id"])
        self.assertEqual(self.request("manager", "claim", claim)[1]["claimed"], True)

    def test_same_ca_does_not_grant_other_roles(self):
        for client, denied in (("manager", ("register",)),
                               ("observer", ("bind", "register", "claim", "release")),
                               ("worker", ("bind", "inspect", "claim", "release")),
                               ("unknown", ("bind", "register", "inspect"))):
            for operation in denied:
                self.assertEqual(self.request(client, operation)[0], 403)
        self.assertFalse(self.store.mock_calls)

    def test_completion_requires_a_scoped_manager_and_exact_claim_envelope(self):
        for client in ("worker", "observer", "second", "unknown"):
            self.assertEqual(self.request(client, "complete", COMPLETE)[0], 403)
        for malformed in (CLAIM, dict(COMPLETE, extra=True), dict(COMPLETE, execution=[]),
                          dict(COMPLETE, reservation_id=""), dict(COMPLETE, delivery_id="Z" * 32)):
            self.assertEqual(self.request("manager", "complete", malformed)[0], 400)
        self.assertEqual(self.request("manager", "claim", COMPLETE)[0], 400)
        self.assertFalse(self.store.mock_calls)
        self.store.complete.return_value = {"state": "completed"}
        self.assertEqual(self.request("manager", "complete", COMPLETE), (200, {"state": "completed"}))
        self.store.complete.assert_called_once_with(
            BINDING, CLAIM["reservation_id"], CLAIM["delivery_id"], EXECUTION)
        self.store.complete.side_effect = ValueError("Unconfirmed execution")
        bad = dict(COMPLETE, execution=dict(EXECUTION, deleted=False))
        self.assertEqual(self.request("manager", "complete", bad)[0], 409)

    def test_pinned_certificate_requires_one_matching_uri_san(self):
        for name, role, operation in (("unknown", "observer", "inspect"),
                                      ("ambiguous", "observer", "inspect"),
                                      ("worker", "manager", "bind"),
                                      ("second", "manager", "bind")):
            self.write_policy([self.principal(role, name)])
            self.assertEqual(self.request(name, operation)[0], 403)
        self.assertFalse(self.store.mock_calls)

    def test_revocation_and_policy_loss_take_effect_without_restart(self):
        self.store.inspect.return_value = {"state": "bound"}
        self.assertEqual(self.request("observer", "inspect")[0], 200)
        replacement = self.policy.with_suffix(".new")
        replacement.write_text(json.dumps(dict(schema=1, principals=self.allowed[:2])))
        replacement.replace(self.policy)
        self.assertEqual(self.request("observer", "inspect")[0], 403)
        self.assertEqual(self.request("manager", "inspect")[0], 200)
        self.policy.unlink()
        self.assertEqual(self.request("manager", "inspect")[0], 403)
        self.assertEqual(self.store.inspect.call_count, 2)

    def test_invalid_entries_invalidate_the_entire_policy(self):
        manager, worker = self.allowed[:2]
        for entry in (None, manager, dict(manager, role="worker"), dict(manager, tenant="other"),
                      dict(worker, unknown=False), dict(worker, role="admin"), dict(worker, role=[]),
                      dict(worker, project="pam/test"), dict(worker, tenant="UPPER"),
                      dict(worker, sha256="A" * 64), dict(worker, sha256="a" * 63)):
            self.write_policy([manager, entry])
            self.assertEqual(self.request("manager", "bind")[0], 403)
        valid = json.dumps(dict(schema=1, principals=self.allowed)).encode()
        for raw in (b"{}", b"\xff", b"[" * 2000, valid + b" " * rpc._POLICY_LIMIT,
                    b'{"schema":1,' + valid[1:], b'{"other":1,' + valid[1:],
                    valid.replace(b"1,", b"true,", 1), valid.replace(b"1,", b"1.0,", 1)):
            self.policy.write_bytes(raw)
            self.assertEqual(self.request("manager", "bind")[0], 403)
        self.assertFalse(self.store.mock_calls)
