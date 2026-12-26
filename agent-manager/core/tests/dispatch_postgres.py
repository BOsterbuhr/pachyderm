"""B06 sidecar. Exercise the real mTLS handlers over the disposable database."""
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

from pach_harness import dispatch_pach, register_worker
from pach_harness.dispatch_demo import certificates
from pach_harness.dispatch_review import project_state
from pach_harness.dispatch_server import DispatchServer
from pach_harness.live_pach import PachError, _encode, _sha
from pach_harness.postgres_dispatch import PostgresDispatchStore
from pach_harness.postgres_store import PostgresStore, StoreError


PROJECT = "pam-dispatch"
ALPHA = dict(schema=1, tenant="alpha", project=PROJECT, dispatch_id="a" * 32,
             attempt_id="b" * 32, input_commit="c" * 32, spec_commit="d" * 32,
             packet_sha256="e" * 64)
BETA = dict(ALPHA, tenant="beta", input_commit="f" * 32, packet_sha256="1" * 64)
LEDGER = "2" * 32


def _identities(root):
    roles = {role: ("alpha", PROJECT, role) for role in ("manager", "worker", "observer")}
    roles["foreign"] = ("beta", PROJECT, "manager")
    pins = certificates(root, PROJECT, principals=roles)
    principals = [dict(tenant=tenant, project=project, role=role, sha256=pins[name])
                  for name, (tenant, project, role) in roles.items()]
    (root / "policy.json").write_text(json.dumps(dict(schema=1, principals=principals)))


@contextmanager
def _serve(root, store):
    with DispatchServer(("127.0.0.1", 0), store, tls_dir=root / "service",
                        identity_policy=root / "policy.json") as server:
        # Redirect only the fixed pilot ports. The production worker and
        # manager still verify the CA, server address and client certificates.
        def forward(host, port, **options):
            if host != "127.0.0.1" or port not in (8443, 18443):
                raise RuntimeError("unexpected dispatch endpoint")
            return HTTPSConnection(*server.server_address, **options)

        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            with (patch.object(dispatch_pach, "HTTPSConnection", forward),
                  patch.object(register_worker, "http") as worker_http,
                  patch.object(register_worker, "_MOUNT", root / "worker")):
                worker_http.client.HTTPSConnection = forward
                yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)
            if thread.is_alive():
                raise RuntimeError("dispatch listener did not stop")


def _register():
    return json.loads(register_worker._register("127.0.0.1", ALPHA))


class _Trial(TestCase):
    def lost(self, server, client, action, body):
        # Drop the response after the handler returns from its transaction.
        committed = []

        def disconnect(handler, status, raw):
            committed.append((status, json.loads(raw)))
            handler.close_connection = True

        with (patch.object(server.RequestHandlerClass, "_reply", disconnect),
              self.assertRaisesRegex(PachError, f"{action} outcome unknown")):
            client(action, body)
        self.assertEqual(len(committed), 1)
        status, result = committed[0]
        self.assertEqual(status, 200)
        return result

    def exercise(self, root, session):
        alpha = PostgresStore("alpha", PROJECT, lambda: session("tenant_a"))
        beta = PostgresStore("beta", PROJECT, lambda: session("tenant_b"))
        manager, worker, observer, foreign = (dispatch_pach.DispatchClient(root / name)
                                              for name in ("manager", "worker", "observer", "foreign"))
        with (closing(PostgresDispatchStore(alpha, LEDGER, initialize=True)) as first,
              closing(PostgresDispatchStore(beta, "3" * 32, initialize=True)) as other):
            with self.assertRaises(ValueError):
                PostgresDispatchStore(alpha, LEDGER, initialize=True)
            with self.assertRaises(ValueError):
                PostgresDispatchStore(alpha, "4" * 32)
            with _serve(root, first) as server:
                for client, action, body in (
                        (worker, "bind", ALPHA), (manager, "register", ALPHA),
                        (observer, "bind", ALPHA), (foreign, "inspect", ALPHA),
                        (manager, "bind", BETA), (worker, "register", dict(ALPHA, project="other"))):
                    with self.assertRaisesRegex(PachError, r"rejected \(403\)"):
                        client(action, body)
                with self.assertRaisesRegex(PachError, r"rejected \(409\)"):
                    worker("register", ALPHA)
                self.assertEqual(manager("bind", ALPHA), {"state": "bound"})
                self.assertEqual(manager("bind", ALPHA), {"state": "bound"})
                with self.assertRaisesRegex(PachError, r"rejected \(409\)"):
                    manager("bind", dict(ALPHA, packet_sha256="0" * 64))
                receipt = self.lost(server, worker, "register", ALPHA)
                self.assertEqual(_register(), receipt)
                self.assertEqual(observer("inspect", ALPHA), dict(
                    state="reserved", receipt=receipt, reservations=1, deliveries=0, claims=0))
                self.assertFalse(alpha.search("pending"))
                release = dict(binding=ALPHA, receipt=receipt)
                with self.assertRaisesRegex(PachError, r"rejected \(403\)"):
                    worker("release", release)
                with self.assertRaisesRegex(PachError, r"rejected \(409\)"):
                    manager("release", dict(release, receipt=dict(receipt, reservation_id="0" * 32)))
                delivery = manager("release", release)
                ident = delivery["delivery_id"]
                claim = dict(binding=ALPHA, reservation_id=receipt["reservation_id"], delivery_id=ident)
                self.assertEqual(delivery, dict(state="released", delivery_id=ident))
                item, = alpha.search("pending")
                self.assertEqual((item.request_id, item.call_id, item.delivery_id),
                                 (UUID(ALPHA["dispatch_id"]), UUID(ALPHA["attempt_id"]), UUID(ident)))

            # A generic v2 lease must not bypass the manager's claim RPC.
            effect = Mock()
            with self.assertRaisesRegex(StoreError, "^refused$"):
                alpha.dispatch(UUID(ident), UUID(int=1), effect)
            effect.assert_not_called()

            # Same project and logical keys under a second database login.
            with self.assertRaises(ValueError):
                other.inspect(ALPHA)
            with self.assertRaisesRegex(StoreError, "^denied$"):
                beta.inspect(UUID(ident))
            with self.assertRaises(ValueError):
                other.bind(dict(BETA, input_commit=ALPHA["input_commit"]))
            other.bind(BETA)
            beta_receipt = other.register(BETA)
            beta_delivery = other.release(BETA, beta_receipt)["delivery_id"]
            self.assertNotEqual(beta_delivery, ident)
            self.assertNotEqual(beta_receipt["reservation_id"], receipt["reservation_id"])

            with closing(PostgresDispatchStore(alpha, LEDGER)) as next_writer:
                with self.assertRaises(ValueError):
                    first.claim(ALPHA, receipt["reservation_id"], ident)
                with self.assertRaises(ValueError):
                    first.inspect(ALPHA)
                with _serve(root, next_writer) as server:
                    self.assertEqual(_register(), receipt)
                    self.assertEqual(manager("release", release), delivery)
                    with self.assertRaisesRegex(PachError, r"rejected \(409\)"):
                        manager("claim", dict(claim, delivery_id=beta_delivery))
                    self.assertEqual(manager("claim", claim), dict(claimed=True, delivery_id=ident))
                    execution = dict(delivery_id=ident, sandbox_id="sandbox-test", deleted=True,
                                     policy_sha256="9" * 64, result=dict(decision="HOLD", shortfall_m=100))
                    complete = dict(claim, execution=execution)
                    self.assertEqual(self.lost(server, manager, "complete", complete),
                                     dict(state="completed", delivery_id=ident))

            with closing(PostgresDispatchStore(alpha, LEDGER)) as latest, _serve(root, latest):
                self.assertEqual(manager("claim", claim), dict(claimed=False, delivery_id=ident))
                self.assertEqual(manager("complete", complete), dict(state="completed", delivery_id=ident))
                with self.assertRaisesRegex(PachError, r"rejected \(409\)"):
                    manager("complete", dict(complete, execution=dict(execution, sandbox_id="changed")))
                self.assertEqual(observer("inspect", ALPHA), dict(
                    state="completed", receipt=receipt, execution=execution,
                    reservations=1, deliveries=1, claims=1))
                saved = alpha.inspect(UUID(ident))
                self.assertEqual((saved.state, saved.receipt_sha256), ("confirmed", _sha(_encode(execution))))
                self.assertFalse(alpha.search("pending") or alpha.search("held"))

            # Alpha's replacement writers do not fence beta. A lost grant
            # leaves beta's one execution permanently consumed until reconciled.
            pending = dict(binding=BETA, reservation_id=beta_receipt["reservation_id"],
                           delivery_id=beta_delivery)
            with _serve(root, other) as server:
                self.assertEqual(self.lost(server, foreign, "claim", pending),
                                 dict(claimed=True, delivery_id=beta_delivery))
        with closing(PostgresDispatchStore(beta, "3" * 32)) as reopened, _serve(root, reopened):
            self.assertEqual(foreign("claim", pending), dict(claimed=False, delivery_id=beta_delivery))
            view = project_state(foreign, BETA)
            self.assertEqual((view["state"], view["outcome"], view["guidance"]),
                             ("claimed", "unknown", "hold"))
            self.assertFalse(beta.search("pending"))
            held, = beta.search("held")
            self.assertEqual((held.delivery_id, held.state), (UUID(beta_delivery), "in_flight"))


def dispatch_trial(session):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _identities(root)
        _Trial().exercise(root, session)
    print("PostgreSQL dispatch verified")
