"""Observe a changing companion simulation over real loopback mutual TLS."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import ssl
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from pach_harness.controlled_view import ControlledViewServer
from pach_harness.dispatch_demo import certificates

if __package__:
    from . import test_controlled_steps as steps, test_view_service as views
else:
    import test_controlled_steps as steps
    import test_view_service as views


BODY = "UnpublishedArtifactBody"
ROLES = {
    "reviewer": ("pilot", "review", "observer"),
    "peer": ("pilot", "review", "observer"),
    "unlisted": ("pilot", "review", "observer"),
    "foreign": ("other", "review", "observer"),
    "sibling": ("pilot", "other", "observer"),
    "manager": ("pilot", "review", "manager"),
}


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for disposable credentials")
class ControlledViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.tls = Path(temp.name)
        cls.pins = certificates(cls.tls, "review", principals=ROLES)

    def setUp(self):
        self.case = steps.ControlledStepsTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.run_id = self.case.run_id
        self.service = self.case.bind()
        self.policy = self.case.path.parent / "observers.json"
        self.allow("reviewer", "peer", "foreign", "sibling", "manager")
        self.options = dict(port=0, control_db=self.case.path, tenant="pilot", project="review",
                            run_id=self.run_id, revision=steps.PIN, tls_dir=self.tls / "service",
                            identity_policy=self.policy)

    def allow(self, *names):
        entries = []
        for name in names:
            tenant, project, role = ROLES[name]
            entries.append(dict(tenant=tenant, project=project, role=role, sha256=self.pins[name]))
        pending = self.policy.with_suffix(".pending")
        pending.write_text(json.dumps(dict(schema=1, principals=entries)))
        pending.chmod(0o600)
        pending.replace(self.policy)

    def start(self):
        self.server = self.enterContext(ControlledViewServer(**self.options))
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def request(self, path="/", **kwargs):
        # Reuse the native viewer's checks of response headers, pins and errors.
        body = views.ViewTests.request(self, path, **kwargs)
        for value in (BODY, "private-call", *self.case.config["actors"].values()):
            self.assertNotIn(value.encode(), body)
        return body

    def snapshot(self):
        page = self.request().decode()
        self.assertIn("Local simulation", page)
        self.assertIn("Search events", page)
        return json.loads(page.split('id="snapshot">')[1].split("</script>")[0])

    def test_live_projection_cursor_and_search_withhold_artifact_body(self):
        self.start()
        self.assertEqual(self.snapshot()["version"], 0)
        self.assertEqual(json.loads(self.request("/events"))["control_state"], "active")
        self.case.step(self.service, "a1", 0, "spawn_agent", name="Capacity", task="Check quota")
        self.case.step(self.service, "a2", 1, "pfs_put", path="quota.md", content=BODY, key="private-call")
        self.case.step(self.service, "a1", 2, "wait_agent", id="a2")
        self.case.step(self.service, "a2", 3, "pps_run", pipeline="review-notes", commit="c1")
        self.case.step(self.service, "a2", 4, "complete", result="HOLD")
        snapshot = self.snapshot()
        self.assertEqual((snapshot["run_id"], snapshot["version"]), (self.run_id, 5))
        self.assertEqual(snapshot["agents"][1]["parent_id"], "a1")
        self.assertEqual(snapshot["jobs"][0]["input_commit"], "c1")
        self.assertEqual(snapshot["artifacts"][0]["digest"], sha256(BODY.encode()).hexdigest())
        self.assertTrue(all("content" not in f for f in snapshot["artifacts"]))
        for query, expected in (("", [2, 3, 4, 5]), ("&q=CaPaCiTy", [2, 3, 4, 5]),
                                ("&q=pps_run", [4]), ("&q=" + BODY, [])):
            with self.subTest(query=query):
                changes = json.loads(self.request("/events?after=1" + query))
                self.assertEqual((changes["run_id"], changes["version"], changes["next"]), (self.run_id, 5, 5))
                self.assertEqual([e["seq"] for e in changes["events"]], expected)
                self.assertEqual(changes["target_effect"], "unknown")
        self.case.step(self.service, "a1", 5, "complete", result="HOLD")
        final = json.loads(self.request("/events?after=5"))
        self.assertEqual((final["control_state"], final["version"], final["next"]), ("completed", 6, 6))
        self.assertEqual([e["seq"] for e in final["events"]], [6])

    def test_revocation_and_suspension_at_unchanged_cursor(self):
        self.case.step(self.service, "a1", 0, "list_agents")
        self.start()
        path = "/events?after=1"
        self.assertEqual(json.loads(self.request(path))["control_state"], "active")
        self.case.db.suspend(steps.OWNER, self.run_id)
        status = json.loads(self.request(path))
        self.assertEqual((status["control_state"], status["events"]), ("suspended", []))
        self.allow("peer")
        for route in (path, "/", "/events?q=list_agents"):
            self.request(route, status=403)
        self.assertEqual(json.loads(self.request(path, name="peer")), status)
        self.policy.unlink()
        self.request(path, name="peer", status=403)

    def test_reauthorize_after_read_before_returning_page(self):
        self.start()
        read = self.server.store.read

        def revoke_during_read(*, after):
            result = read(after=after)
            self.allow("peer")
            return result

        with patch.object(self.server.store, "read", side_effect=revoke_during_read) as load:
            self.request(status=403)
            load.assert_called_once()
        self.request(name="peer")

    def test_cancelled_child_leaves_a_visible_hold(self):
        self.start()
        self.case.step(self.service, "a1", 0, "spawn_agent", name="Capacity", task="Check quota")
        self.case.step(self.service, "a2", 1, "list_agents")
        self.case.step(self.service, "a1", 2, "cancel_agent", id="a2")
        self.case.step(self.service, "a1", 3, "complete", result="PASS")
        self.assertEqual(json.loads(self.request("/events?after=4"))["control_state"], "held")
        tree = self.snapshot()
        self.assertEqual([a["status"] for a in tree["agents"]], ["incomplete", "cancelled"])
        self.assertNotIn("PASS", tree["agents"][0]["result"])

    def test_refuse_unbound_root_or_wrong_operator_pins(self):
        unbound = self.case.db.submit(steps.OWNER, "unused", "No tree", steps.PIN, 3)["run_id"]
        for change in (dict(run_id=unbound), dict(project="other"), dict(tenant="other"),
                       dict(revision="c" * 64)):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                with ControlledViewServer(**(self.options | change)):
                    self.fail("Accepted a mismatched operator pin")

    def test_foreign_principals_and_mutations_are_denied_without_writes(self):
        before = self.case.path.read_bytes()
        self.start()
        self.request()
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            self.request(name=None)
        for name in ("foreign", "sibling", "manager", "unlisted"):
            with self.subTest(name=name):
                self.request(name=name, status=403)
                self.request("/events", name=name, status=403)
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            self.request("/events", method=method, status=403)
        self.request("/control/v1/suspend", method="POST", status=403)
        self.request("/manager/v1/step", method="POST", status=403)
        self.assertEqual(self.case.path.read_bytes(), before)

    def test_server_pins_one_of_two_runs_in_the_same_project(self):
        self.case.step(self.service, "a1", 0, "list_agents")
        other_goal = "UnrelatedReviewGoal"
        other = self.case.db.submit(steps.OWNER, "another", other_goal, steps.PIN, 22)["run_id"]
        cfg = dict(self.case.config, key="another", goal=other_goal)
        service = steps.ControlledSteps(self.case.path, other, steps.PIN, cfg, create=True)
        second = steps.ControlledStepsTests()
        second.run_id = other
        second.step(service, "a1", 0, "pfs_put", path=other_goal, content="Other case")
        self.assertEqual(self.case.export()["remaining"], 21)
        self.start()
        self.assertEqual(self.snapshot()["run_id"], self.run_id)
        for path in ("/", "/events", "/events?q=" + other_goal):
            body = self.request(path)
            self.assertNotIn(other.encode(), body)
            self.assertNotIn(other_goal.encode(), body)
        for path in ("/?run_id=" + other, "/events?run_id=" + other, "/events?project=other",
                     "/events?tenant=other", "/events?after=2", "/events?after=0&after=1"):
            self.request(path, status=403)
