"""Exercise CHG-1842 through the companion, six scoped clients and a separate viewer."""
from hashlib import sha256
import json
import shutil
from threading import Thread
import unittest

from pach_harness.controlled_view import ControlledViewServer
from pach_harness.dispatch_demo import certificates
from pach_harness.native_identity import Principal
from pach_harness.run_control import RunControl
from pach_harness.tree import AgentTree, TOOLS
from pach_harness.tree_fixture import GOAL, TreeFixture
from pach_harness.view_probe import _get

if __package__:
    from . import test_controlled_service as services
else:
    import test_controlled_service as services


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for disposable credentials")
class ControlledScenario(unittest.TestCase):
    command = services.ControlledServiceTests.command
    server = services.ControlledServiceTests.server
    host = services.ControlledServiceTests.host

    def issue(self, name, clients, role):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        pins = certificates(directory, "review", principals={c: ("pilot", "review", role) for c in clients})
        policy = directory / "policy.json"
        entries = [dict(sha256=pins[c], role=role, tenant="pilot", project="review") for c in clients]
        policy.write_text(json.dumps(dict(schema=1, principals=entries)))
        policy.chmod(0o600)
        return directory, policy, {c: pins[c] for c in clients}

    def test_review_across_three_mutually_authenticated_listeners(self):
        control = services.companion.CompanionRestart()
        self.addCleanup(control.doCleanups)
        control.setUp()
        self.control, self.root = control, control.tmp
        self.tls, self.policy, pins = self.issue("steps", [f"a{i}" for i in range(1, 7)], "manager")
        viewer, policy, _ = self.issue("viewer", ["reader"], "observer")
        self.config = self.root / "admission.json"
        self.config.write_text(json.dumps(dict(schema=1, tenant="pilot", project="review", key="case",
                                               budget=22, goal=GOAL, actors=pins)))
        self.config.chmod(0o600)
        owner = Principal(control.grants[0]["sha256"], "pilot", "review", "manager", "robot:manager")
        RunControl(control.db).register_revision(owner, services.PIN, list(TOOLS))
        with control.server():
            run = control.client("manager", "submit", "--revision", services.PIN, "--budget", "22",
                                 "--key", "case", "--goal", GOAL)
            self.submitted = run["run_id"]
            with self.server(create=True):
                self.assertEqual(self.run_id, self.submitted)
                listener = self.enterContext(ControlledViewServer(
                    0, control_db=control.db, tenant="pilot", project="review", run_id=self.run_id,
                    revision=services.PIN, tls_dir=viewer / "service", identity_policy=policy))
                thread = Thread(target=listener.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                self.addCleanup(thread.join, 3)
                self.addCleanup(listener.shutdown)
                self.assertEqual(json.loads(_get(viewer, listener.server_port, "reader", "/events"))["version"], 0)

            # Retain a reference tree in the scripted host. All service state
            # below is observed over TLS, including after a listener restart.
            fixture, expected = TreeFixture(), AgentTree.initial(GOAL)
            for start, end in ((0, 10), (10, 22)):
                with self.server():
                    for index in range(start, end):
                        context = AgentTree.turn_context(expected, 22 - index)
                        actor = context["agent"]["id"]
                        step = fixture.next_call(context)
                        if step["tool"] == "pfs_put":
                            step["args"]["path"] = step["args"]["path"].lstrip("/")
                        request = dict(call_id=f"step-{index}", checkpoint=index,
                                       call=dict(name=step["tool"], arguments=dict(args=step["args"],
                                                                                  reason=step["reason"])))
                        reply = self.host(actor).step(**request)
                        result, event = AgentTree.simulate(expected, step)
                        self.assertEqual(reply["data"]["outcome"]["result"], result)
                        if index == 0:
                            retry = self.host(actor).step(**request)
                            self.assertEqual(retry["data"], reply["data"])
                            self.assertNotEqual(retry["delivery_id"], reply["delivery_id"])
                        change = json.loads(_get(viewer, listener.server_port, "reader", f"/events?after={index}"))
                        self.assertEqual((change["version"], change["next"]), (index + 1, index + 1))
                        row, = change["events"]
                        self.assertEqual({k: row[k] for k in event}, event)
                        self.assertEqual(change["target_effect"], "unknown")
                status = control.client("observer", "inspect", self.run_id)
                self.assertEqual(status["remaining"], 22 - end)
                self.assertEqual(status["state"], "active" if end == 10 else "completed")
            html = _get(viewer, listener.server_port, "reader", "/").decode()
            snapshot = json.loads(html.split('id="snapshot">')[1].split("</script>")[0])
            self.assertEqual(len(snapshot["agents"]), 6)
            self.assertIn("HOLD", snapshot["agents"][0]["result"])
            self.assertEqual(snapshot["jobs"][0]["output_commit"], "c2")
            first = snapshot["artifacts"][0]
            self.assertEqual(first["digest"], sha256(expected["artifacts"][0]["content"].encode()).hexdigest())
            self.assertFalse(any("content" in item for item in snapshot["artifacts"]))
            summary = control.client("observer", "export", self.run_id, "--output", self.root / "summary.json")
            self.assertEqual((summary["status"], summary["integrity"], summary["target_effect"]),
                             ("ready", "unsigned", "unknown"))
