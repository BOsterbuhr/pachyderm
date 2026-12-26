"""Local run control through a real loopback TLS connection and disposable test identities."""
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPSConnection
from io import StringIO
import json
from pathlib import Path
import shutil
import ssl
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from pach_harness import companion as cli
from pach_harness import companion_server as rpc

if __package__:
    from .test_dispatch_server import _certificates, _pin
else:
    from test_dispatch_server import _certificates, _pin


SCOPE = dict(tenant="pilot", project="review")
PEERS = {"manager": ("manager", "pilot", "review"),
         "observer": ("observer", "pilot", "review"),
         "worker": ("worker", "pilot", "review"),
         "foreign": ("manager", "other", "review"),
         "sibling": ("manager", "pilot", "sibling")}


def request(operation, **args):
    return dict(schema=1, request_id="a" * 32, operation=operation, **SCOPE, args=args)


class CommandTests(unittest.TestCase):
    def test_missing_scope_or_unknown_argument_never_echoes_input(self):
        with patch.object(cli, "_exchange") as transport:
            for args in (["inspect", "a" * 32], ["--principal", "secret-in-arg"]):
                with redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
                    cli.main(args)
                self.assertNotIn("secret-in-arg", error.getvalue())
            transport.assert_not_called()

    def test_reject_stale_foreign_unredacted_and_inconsistent_replies(self):
        run = dict(run_id="a" * 32, revision="b" * 64, budget=5, remaining=4, state="completed",
                   status="ready", integrity="unsigned", target_effect="unknown", **SCOPE)
        for change in (dict(run_id="c" * 32), dict(project="other"), dict(tenant="foreign"),
                       dict(goal="hidden"), dict(integrity="signed"), dict(target_effect="confirmed"),
                       dict(remaining=6), dict(state="active"), dict(status="pending")):
            def transport(endpoint, directory, operation, request):
                body = {k: v for k, v in request.items() if k != "args"}
                return 200, dict(body, result=run | change)

            with patch.object(cli, "_exchange", transport), self.assertRaises(ValueError):
                cli._invoke("https://127.0.0.1:8443", Path("/private"), "pilot", "review",
                            "export", dict(run_id=run["run_id"]))
        with patch.object(cli, "_exchange", side_effect=TimeoutError) as transport, self.assertRaises(TimeoutError):
            cli._invoke("https://127.0.0.1:8443", Path("/private"), "pilot", "review",
                        "suspend", dict(run_id=run["run_id"]))
        transport.assert_called_once()

    def test_only_literal_loopback_with_explicit_port(self):
        self.assertEqual(cli._port("https://127.0.0.1:8443"), 8443)
        for uri in ("http://127.0.0.1:8443", "https://127.0.0.1", "https://127.0.0.1:0",
                    "https://127.0.0.1:8443/", "https://localhost:8443", "https://192.0.2.1:8443",
                    "https://127.0.0.1:70000", "https://127.0.0.1:8443@other:8443"):
            with self.subTest(endpoint=uri), self.assertRaises(ValueError):
                cli._port(uri)

    def test_no_listener_without_explicit_identity_policy(self):
        with self.assertRaises(ValueError):
            rpc.ControlServer(0, Mock(), identity_policy=None, tls_dir="/missing")

    def test_no_overwrite_or_partial_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "review.json"
            cli._write_export(path, {"version": 1})
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                cli._write_export(path, {"version": 2})
            self.assertEqual(json.loads(path.read_bytes()), {"version": 1})
            self.assertEqual(list(Path(tmp).iterdir()), [path])


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for ephemeral certificates")
class CompanionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.tls = Path(directory.name)
        uris = {name: [f"spiffe://pam.local/{tenant}/{project}/{role}"]
                for name, (role, tenant, project) in PEERS.items()}
        _certificates(cls.tls, uris)
        for name in (*PEERS, "unknown"):
            folder = cls.tls / name
            folder.mkdir()
            for source, dest in (("ca.crt", "ca.crt"), (name + ".crt", "tls.crt"),
                                 (name + ".key", "tls.key")):
                shutil.copyfile(cls.tls / source, folder / dest)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = self.root / "policy.json"
        self.grants = [dict(sha256=_pin(self.tls, name), role=role, tenant=tenant, project=project)
                       for name, (role, tenant, project) in PEERS.items()]
        self.policy.write_text(json.dumps(dict(schema=1, principals=self.grants)))

    def start(self, store):
        self.server = rpc.ControlServer(0, store, identity_policy=self.policy, tls_dir=self.tls)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"https://127.0.0.1:{self.server.server_port}"

    def test_reject_no_certificate_unknown_role_scope_and_revocation(self):
        store = Mock()
        self.start(store)
        context = ssl.create_default_context(cafile=self.tls / "ca.crt")
        conn = HTTPSConnection(*self.server.server_address, context=context, timeout=3)
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            try:
                conn.request("POST", "/control/v1/inspect", body=b"{}")
                conn.getresponse()
            finally:
                conn.close()
        for name, op in (("unknown", "inspect"), ("worker", "inspect"), ("foreign", "inspect"),
                         ("sibling", "inspect"), ("observer", "submit"), ("observer", "suspend")):
            with self.subTest(name=name, op=op), self.assertRaises(PermissionError):
                cli._exchange(self.endpoint, self.tls / name, op, request(op, run_id="b" * 32))
        self.policy.write_text(json.dumps(dict(schema=1, principals=[])))
        with self.assertRaises(PermissionError):
            cli._exchange(self.endpoint, self.tls / "manager", "inspect", request("inspect", run_id="b" * 32))
        self.assertFalse(store.mock_calls)

    def invoke(self, *args, name="manager", tenant="pilot", project="review", success=True):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = cli.main(["--endpoint", self.endpoint, "--tenant", tenant, "--project", project,
                             "--tls-dir", str(self.tls / name), *args])
        self.assertEqual(code, 0 if success else 2, err.getvalue())
        for private in ("Synthetic goal", "review-key", str(self.root), str(self.tls), _pin(self.tls, name)):
            self.assertNotIn(private, out.getvalue() + err.getvalue())
        if not success:
            self.assertFalse(out.getvalue())
            return err.getvalue()
        self.assertFalse(err.getvalue())
        return json.loads(out.getvalue())

    def begin(self):
        self.control = rpc.RunControl(self.root / "control.db")
        self.start(self.control)
        self.submit = ("submit", "--key", "review-key", "--goal", "Synthetic goal",
                       "--revision", "a" * 64, "--budget", "5")
        self.run = self.invoke(*self.submit)

    def test_idempotency_pending_and_suspension(self):
        self.begin()
        self.assertEqual(self.run, self.invoke(*self.submit))
        self.assertIn("conflict", self.invoke(*self.submit[:-1], "6", success=False))
        ident = self.run["run_id"]
        self.assertEqual(self.invoke("inspect", ident, name="observer"), self.run)
        path = self.root / "view.json"
        for state in ("active", "suspended"):
            result = self.invoke("export", ident, "--output", str(path), name="observer")
            self.assertEqual((result["state"], result["status"]), (state, "pending"))
            self.assertFalse(path.exists())
            if state == "active":
                self.invoke("suspend", ident, name="observer", success=False)
                self.assertEqual(self.invoke("suspend", ident)["state"], "suspended")
                self.assertEqual(self.invoke("inspect", ident)["state"], "suspended")

    def test_ready_export_requires_internal_completion_and_stays_unsigned(self):
        self.begin()
        ident = self.run["run_id"]
        with self.assertRaises(ValueError):
            cli._exchange(self.endpoint, self.tls / "manager", "publish", request("publish", run_id=ident))
        manager = rpc.Principal(_pin(self.tls, "manager"), "pilot", "review", "manager", "robot:manager")
        attempt = self.control.attempt(manager, ident, "final", "complete", "b" * 64)["attempt_id"]
        generation = self.control.claim(manager, ident, attempt, "worker1")
        self.control.publish(manager, ident, attempt, "worker1", generation, "c" * 64)
        path = self.root / "view.json"
        result = self.invoke("export", ident, "--output", str(path), name="observer")
        self.assertEqual(result, json.loads(path.read_bytes()))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["integrity"], "unsigned")
        self.assertEqual(result["target_effect"], "unknown")
        self.assertEqual(set(result), {"tenant", "project", "run_id", "revision", "state", "budget",
                                       "remaining", "status", "integrity", "target_effect"})
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.invoke("export", ident, "--output", str(path), success=False)
        self.assertEqual(result, json.loads(path.read_bytes()))

    def test_same_key_across_two_projects_and_tenants_is_isolated(self):
        self.begin()
        run_ids = {self.run["run_id"]}
        for name in ("sibling", "foreign"):
            _, tenant, project = PEERS[name]
            identity = dict(name=name, tenant=tenant, project=project)
            result = self.invoke(*self.submit, **identity)
            self.assertNotIn(result["run_id"], run_ids)
            run_ids.add(result["run_id"])
            self.invoke("inspect", result["run_id"], success=False)
            self.invoke("inspect", self.run["run_id"], **identity, success=False)
            self.invoke("suspend", self.run["run_id"], **identity, success=False)
        self.assertEqual(self.invoke("inspect", self.run["run_id"]), self.run)

    def test_reject_asserted_identity_and_malformed_input_before_storage(self):
        store = Mock()
        self.start(store)
        fields = dict(key="review-key", goal="Synthetic goal", budget=5, revision="a" * 64)
        for bad in (dict(request("submit", **fields), role="observer"), request("submit", **fields, actor="a1"),
                    request("submit", **dict(fields, budget=True)), request("submit", **dict(fields, budget=101)),
                    request("submit", **dict(fields, goal="é" * 251)),
                    request("submit", **dict(fields, revision="latest")),
                    request("submit", **dict(fields, key="k" * 65)),
                    dict(request("submit", **fields), operation="inspect")):
            with self.assertRaises(ValueError):
                cli._exchange(self.endpoint, self.tls / "manager", "submit", bad)
        self.assertFalse(store.mock_calls)
