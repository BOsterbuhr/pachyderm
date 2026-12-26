"""Exercise the dispatch client, mTLS server and persistent store on loopback."""
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from pach_harness import dispatch_pach
from pach_harness.dispatch_server import DispatchServer
from pach_harness.dispatch_store import DispatchStore
from pach_harness.live_pach import PachError

if __package__:
    from .test_dispatch_server import BINDING, _certificates
else:
    from test_dispatch_server import BINDING, _certificates


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed for ephemeral certificates")
class DispatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.settings = _certificates(self.root)
        self.manager = self.client("manager")
        self.worker = self.client("worker")

    def client(self, role):
        directory = self.root / role
        directory.mkdir()
        shutil.copy(self.root / "ca.crt", directory)
        for suffix in (".crt", ".key"):
            shutil.copy(self.root / (role + suffix), directory / ("tls" + suffix))
        return dispatch_pach.DispatchClient(directory)

    @contextmanager
    def serve(self):
        # Each restart reopens the same database on a fresh ephemeral port.
        address = ("127.0.0.1", 0)
        with (closing(DispatchStore(self.root / "dispatch.sqlite")) as store,
              DispatchServer(address, store, tls_dir=self.root, **self.settings) as server):
            def connect(host, port, **options):
                self.assertEqual((host, port), ("127.0.0.1", 18443))
                return HTTPSConnection(*server.server_address, **options)

            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                with patch.object(dispatch_pach, "HTTPSConnection", connect):
                    yield server
            finally:
                server.shutdown()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

    def lose_reply(self, server, client, operation):
        # Drop the HTTP response after the store commits. Observe the original
        # response here only to compare it with the result after restart.
        replies = []

        def drop(handler, status, body):
            replies.append((status, body))
            handler.close_connection = True

        with (patch.object(server.RequestHandlerClass, "_reply", drop),
              self.assertRaisesRegex(PachError, f"{operation} outcome unknown")):
            client(operation, BINDING)
        self.assertEqual(len(replies), 1)
        status, body = replies[0]
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_lost_registration_and_duplicate_delivery_across_restarts(self):
        with self.serve() as server:
            self.assertEqual(self.manager("bind", BINDING), {"state": "bound"})
            original = self.lose_reply(server, self.worker, "register")
        with self.serve():
            receipt = self.worker("register", BINDING)
            self.assertEqual(receipt, original)
            self.assertRegex(receipt["reservation_id"], "^[a-f0-9]{32}$")
            self.assertEqual(receipt, dict(BINDING, reservation_id=receipt["reservation_id"]))
            self.assertEqual(self.manager("inspect", BINDING), dict(
                state="reserved", receipt=receipt, reservations=1, deliveries=0, claims=0))
            release = dict(binding=BINDING, receipt=receipt)
            delivery = self.manager("release", release)
            ident = delivery["delivery_id"]
            self.assertRegex(ident, "^[a-f0-9]{32}$")
            self.assertEqual(delivery, dict(state="released", delivery_id=ident))
        with self.serve():
            self.assertEqual(self.manager("release", release), delivery)
            self.assertEqual(self.manager("claim", BINDING), dict(claimed=True, delivery_id=ident))
        with self.serve():
            self.assertEqual(self.worker("register", BINDING), receipt)
            self.assertEqual(self.manager("release", release), delivery)
            self.assertEqual(self.manager("claim", BINDING), dict(claimed=False, delivery_id=ident))
            self.assertEqual(self.manager("inspect", BINDING), dict(
                state="claimed", receipt=receipt, reservations=1, deliveries=1, claims=1))

    def test_lost_claim_is_never_granted_again(self):
        with self.serve() as server:
            self.manager("bind", BINDING)
            receipt = self.worker("register", BINDING)
            delivery = self.manager("release", dict(binding=BINDING, receipt=receipt))
            granted = self.lose_reply(server, self.manager, "claim")
            self.assertEqual(granted, dict(claimed=True, delivery_id=delivery["delivery_id"]))
        with self.serve():
            self.assertEqual(self.manager("claim", BINDING), dict(granted, claimed=False))
            self.assertEqual(self.manager("inspect", BINDING)["claims"], 1)

    def test_wrong_role_or_binding_cannot_advance_dispatch(self):
        with self.serve():
            with self.assertRaisesRegex(PachError, r"bind rejected \(403\)"):
                self.worker("bind", BINDING)
            with self.assertRaisesRegex(PachError, r"register rejected \(409\)"):
                self.worker("register", BINDING)
            self.manager("bind", BINDING)
            with self.assertRaisesRegex(PachError, r"register rejected \(403\)"):
                self.manager("register", BINDING)
            with self.assertRaisesRegex(PachError, r"register rejected \(409\)"):
                self.worker("register", dict(BINDING, input_commit="0" * 32))
            self.assertEqual(self.manager("inspect", BINDING)["state"], "bound")
            receipt = self.worker("register", BINDING)
            release = dict(binding=BINDING, receipt=receipt)
            with self.assertRaisesRegex(PachError, r"release rejected \(403\)"):
                self.worker("release", release)
            wrong = dict(receipt, reservation_id="0" * 32)
            with self.assertRaisesRegex(PachError, r"release rejected \(409\)"):
                self.manager("release", dict(release, receipt=wrong))
            with self.assertRaisesRegex(PachError, r"claim rejected \(409\)"):
                self.manager("claim", BINDING)
            self.manager("release", release)
            with self.assertRaisesRegex(PachError, r"claim rejected \(403\)"):
                self.worker("claim", BINDING)
            with self.assertRaisesRegex(PachError, r"claim rejected \(409\)"):
                self.manager("claim", dict(BINDING, packet_sha256="0" * 64))
            self.assertEqual(self.manager("inspect", BINDING), dict(
                state="released", receipt=receipt, reservations=1, deliveries=1, claims=0))
