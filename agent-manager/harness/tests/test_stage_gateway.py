"""B25 guardrails against an in-memory transport and disposable grant ledgers."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.stage_gateway import SimulatedRoute, simulate_scale


class StageGatewayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.requester = Principal("shop", "fixture", "requester")
        self.approver = Principal("shop", "fixture", "approver")
        self.writer = Principal("shop", "fixture", "writer")
        self.controller = Principal("shop", "fixture", "controller")
        self.auditor = Principal("shop", "fixture", "auditor")
        self.roles = {p: p.subject for p in (self.requester, self.approver, self.writer,
                                             self.controller, self.auditor)}
        self.send = Mock(return_value=200)
        self.route = SimulatedRoute(self.send, "stage-01", client_retries=0,
                                    mesh_retries=0, follow_redirects=False)

    def reopen(self, name="case"):
        return SimulatedGrants(self.root / name, "shop", "fixture", self.roles, clock=lambda: 1000)

    def approve(self, grants, call="original"):
        digest = grants.propose(self.requester, "root", call, Scale())
        grants.approve(self.approver, digest)
        return digest

    def test_disabled_by_default_and_unsafe_routes_leave_grant_unused(self):
        book = self.reopen()
        digest = self.approve(book)
        with self.assertRaises(PermissionError):
            simulate_scale(book, self.writer, digest, Scale())
        for change in ({"cluster": "prod-01"}, {"cluster": "stage-01.example"},
                       {"client_retries": 1}, {"mesh_retries": 2}, {"follow_redirects": True},
                       {"mesh_retries": None}, {"client_retries": False}, {"follow_redirects": 0}):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                simulate_scale(book, self.writer, digest, Scale(), route=replace(self.route, **change))
        self.assertEqual(book.inspect(self.auditor, digest)["state"], "approved")
        self.send.assert_not_called()

    def test_authority_and_suspension_are_enforced_before_contact(self):
        book = self.reopen()
        digest = self.approve(book)
        peers = {role: replace(p, tenant="peer") for p, role in self.roles.items()}
        foreign = SimulatedGrants(self.root / "foreign", "peer", "fixture",
                                  {p: role for role, p in peers.items()})
        other = foreign.propose(peers["requester"], "root", "original", Scale())
        foreign.approve(peers["approver"], other)
        with self.assertRaises(PermissionError):
            simulate_scale(foreign, peers["writer"], other, Scale(), route=self.route)
        with self.assertRaises(PermissionError):
            simulate_scale(book, self.approver, digest, Scale(), route=self.route)
        book.suspend(self.controller, "root")
        book.suspend(self.controller, "root", False)
        with self.assertRaises(PermissionError):
            simulate_scale(self.reopen(), self.writer, digest, Scale(), route=self.route)
        self.send.assert_not_called()

    def test_substitutions_burn_the_approval_without_sending(self):
        book = self.reopen()
        for change in ({"cluster": "prod-01"}, {"namespace": "other"}, {"deployment": "cart/.."},
                       {"operation": "delete"}, {"uid": "U2"}, {"resource_version": "R2"},
                       {"previous": 4}, {"replicas": 5.0}, {"replicas": 6}):
            digest = self.approve(book, str(change))
            for request in (replace(Scale(), **change), Scale()):
                with self.subTest(change=change), self.assertRaises(PermissionError):
                    simulate_scale(book, self.writer, digest, request, route=self.route)
            self.assertEqual(book.inspect(self.auditor, digest)["state"], "revoked")
        self.send.assert_not_called()

    def test_one_conditional_patch_after_durable_intent_requires_independent_receipt(self):
        book = self.reopen()
        digest = self.approve(book)
        intent = []

        def receive(request):
            intent.append(self.reopen().inspect(self.auditor, digest))
            return 200

        self.send.side_effect = receive
        attempt = simulate_scale(book, self.writer, digest, Scale(), route=self.route)
        self.send.assert_called_once()
        request, = self.send.call_args.args
        self.assertEqual((intent[0]["attempt"], intent[0]["state"], intent[0]["reply"]),
                         (attempt, "unknown", None))
        self.assertEqual((request.attempt, request.cluster, request.method, request.content_type),
                         (attempt, "stage-01", "PATCH", "application/json-patch+json"))
        self.assertEqual(request.path, "/apis/apps/v1/namespaces/shop/deployments/cart/scale")
        self.assertEqual(json.loads(request.body), [
            {"op": "test", "path": "/metadata/uid", "value": "U1"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "R1"},
            {"op": "test", "path": "/spec/replicas", "value": 3},
            {"op": "replace", "path": "/spec/replicas", "value": 5},
        ])
        result = book.inspect(self.auditor, digest)
        self.assertEqual((result["state"], result["reply"]), ("unknown", 200))
        book.observe(self.auditor, digest, attempt, Scale(), 200, False)
        self.assertEqual(book.inspect(self.auditor, digest)["state"], "applied")

    def test_racing_target_changes_fail_the_patch_and_never_refresh(self):
        for field, value in (("uid", "U2"), ("resourceVersion", "R2"), ("replicas", 4)):
            book = self.reopen(field)
            digest = self.approve(book)
            target = {"uid": "U1", "resourceVersion": "R1", "replicas": 3, field: value}
            original = target.copy()

            def receive(request):
                for op in json.loads(request.body):
                    key = op["path"].split("/")[-1]
                    if op["op"] == "test" and target[key] != op["value"]:
                        return 422
                    if op["op"] == "replace":
                        target[key] = op["value"]
                return 200

            send = Mock(side_effect=receive)
            simulate_scale(book, self.writer, digest, Scale(), route=replace(self.route, send_once=send))
            send.assert_called_once()
            self.assertEqual(target, original)
            row = book.inspect(self.auditor, digest)
            self.assertEqual((row["reply"], row["state"]), (422, "unknown"))

    def test_no_redirect_retry_or_replacement_dispatch_while_unknown(self):
        for reply in (307, 409, 429, 503, None):
            with self.subTest(reply=reply):
                name = str(reply)
                book = self.reopen(name)
                digest = self.approve(book)
                send = Mock(return_value=reply, side_effect=TimeoutError if reply is None else None)
                route = replace(self.route, send_once=send)
                attempt = simulate_scale(book, self.writer, digest, Scale(), route=route)
                reopened = self.reopen(name)
                row = reopened.inspect(self.auditor, digest)
                self.assertEqual((row["state"], row["reply"], row["attempt"]),
                                 ("unknown", reply, attempt))
                for token in (digest, self.approve(reopened, "another")):
                    with self.assertRaises(PermissionError):
                        simulate_scale(reopened, self.writer, token, Scale(), route=route)
                send.assert_called_once()

    def test_concurrent_deliveries_consume_one_grant_once(self):
        book = self.reopen()
        digest = self.approve(book)

        def deliver(_):
            try:
                return simulate_scale(self.reopen(), self.writer, digest, Scale(), route=self.route)
            except PermissionError:
                return None

        with ThreadPoolExecutor(2) as pool:
            winners = list(filter(None, pool.map(deliver, range(2))))
        self.send.assert_called_once()
        self.assertEqual(winners, [book.inspect(self.auditor, digest)["attempt"]])
