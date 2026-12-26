"""B24 grant trees at the offline CHG-1842 gateway boundary."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from pach_harness.grants import Principal, Scale, SimulatedGrants
from pach_harness.stage_gateway import ScalePatch, SimulatedRoute, simulate_scale


class SuspendedGatewayTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "grants.sqlite"
        self.roles = {Principal("shop", "fixture", role): role
                      for role in ("requester", "approver", "writer", "controller", "auditor")}
        self.requester, self.approver, self.writer, self.controller, self.auditor = self.roles
        self.send = Mock(return_value=200)
        self.route = SimulatedRoute(self.send, "stage-01", client_retries=0,
                                    mesh_retries=0, follow_redirects=False)
        book = self.open()
        for parent, child in (("root", "plan"), ("root", "review"), ("plan", "quota"),
                              ("plan", "inventory"), ("quota", "runner")):
            book.bind_child(self.controller, parent, child)

    def open(self):
        return SimulatedGrants(self.path, "shop", "fixture", self.roles, clock=lambda: 1000)

    def approve(self, run, call):
        book = self.open()
        digest = book.propose(self.requester, run, call, Scale())
        book.approve(self.approver, digest)
        return digest

    def deliver(self, digest):
        return simulate_scale(self.open(), self.writer, digest, Scale(), route=self.route)

    def assert_one_patch(self, attempt):
        self.assertRegex(attempt, "^[0-9a-f]{32}$")
        self.send.assert_called_once_with(ScalePatch(
            attempt=attempt, cluster="stage-01", method="PATCH",
            path="/apis/apps/v1/namespaces/shop/deployments/cart/scale",
            content_type="application/json-patch+json",
            body=(b'[{"op":"test","path":"/metadata/uid","value":"U1"},'
                  b'{"op":"test","path":"/metadata/resourceVersion","value":"R1"},'
                  b'{"op":"test","path":"/spec/replicas","value":3},'
                  b'{"op":"replace","path":"/spec/replicas","value":5}]')))

    def test_only_fresh_approval_reaches_gateway_after_two_holds(self):
        stale = [self.approve(run, "original")
                 for run in ("root", "plan", "review", "quota", "inventory", "runner")]
        book = self.open()
        self.assertEqual(book.suspend(self.controller, "quota"), [])
        quota_hold = book.local_hold(self.controller, "quota")
        self.assertEqual(book.suspend(self.controller, "root"), [])
        root_hold = book.local_hold(self.controller, "root")
        for digest in stale:
            with self.assertRaises(PermissionError):
                self.deliver(digest)
        self.open().suspend(self.controller, "root", False, expected_hold=root_hold)
        with self.assertRaises(PermissionError):
            self.approve("runner", "fresh")
        self.open().suspend(self.controller, "quota", False, expected_hold=quota_hold)
        fresh = book.propose(self.requester, "runner", "fresh", Scale())
        with self.assertRaises(PermissionError):
            self.deliver(fresh)
        book.approve(self.approver, fresh)
        # Try every stale approval before sending the fresh patch, so that
        # the single-ticket unknown fence cannot mask a suspension regression.
        for digest in stale:
            with self.assertRaises(PermissionError):
                self.deliver(digest)
            row = book.inspect(self.auditor, digest)
            self.assertEqual((row["state"], row["attempt"]), ("revoked", None))
        self.send.assert_not_called()
        attempt = self.deliver(fresh)
        with self.assertRaises(PermissionError):
            self.deliver(fresh)
        self.assert_one_patch(attempt)
        row = book.inspect(self.auditor, fresh)
        self.assertEqual((row["attempt"], row["reply"], row["state"]), (attempt, 200, "unknown"))

    def test_lost_descendant_reply_blocks_alternate_dispatch_after_release(self):
        self.send.side_effect = TimeoutError("synthetic lost response")
        original = self.approve("runner", "original")
        sibling = self.approve("review", "unaffected")
        attempt = self.deliver(original)
        book = self.open()
        self.assertEqual(book.suspend(self.controller, "plan"), [attempt])
        hold = book.local_hold(self.controller, "plan")
        self.assertEqual(self.open().suspend(self.controller, "plan", False, expected_hold=hold),
                         [attempt])
        alternate = self.approve("inventory", "alternate")
        for digest in (sibling, alternate):
            with self.assertRaisesRegex(PermissionError, "Prior attempt unresolved"):
                self.deliver(digest)
            row = book.inspect(self.auditor, digest)
            self.assertEqual((row["state"], row["attempt"]), ("approved", None))
        row = book.inspect(self.auditor, original)
        self.assertEqual((row["attempt"], row["reply"], row["state"]), (attempt, None, "unknown"))
        self.assert_one_patch(attempt)
