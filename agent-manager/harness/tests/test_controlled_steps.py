"""Verify atomic simulation, admission and replay without a listener or native services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from pach_harness import envelopes, run_control
from pach_harness.controlled_steps import ControlledSteps
from pach_harness.host_adapter import VERSION
from pach_harness.manager import canonical
from pach_harness.native_identity import Principal
from pach_harness.run_control import ControlError, RunControl
from pach_harness.tree import AgentTree, TOOLS
from pach_harness.tree_fixture import GOAL, TreeFixture


OWNER = Principal("synthetic", "pilot", "review", "manager", "robot:owner")
PIN = sha256(b"fixture").hexdigest()
PATH = "/manager/v1/step"


class ControlledStepsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "control.db"
        self.db = RunControl(self.path)
        self.db.register_revision(OWNER, PIN, list(TOOLS))
        self.config = dict(schema=1, goal=GOAL, key="case", tenant="pilot", project="review",
                           budget=22, actors={f"a{i}": f"{i:064x}" for i in range(1, 7)})
        self.run_id = self.db.submit(OWNER, "case", GOAL, PIN, 22)["run_id"]

    def bind(self, create=True, **updates):
        return ControlledSteps(self.path, self.run_id, PIN, self.config | updates, create=create)

    def export(self):
        return self.db.export(OWNER, self.run_id)

    def step(self, server, actor, number, tool, *, key=None, **args):
        call = dict(name=tool, arguments=dict(args=args, reason="Review the synthetic case."))
        data = dict(version=VERSION, checkpoint=number, run_id=self.run_id, call=call)
        msg = dict(version=envelopes.VERSION, operation="step", call_id=key or f"c{number}", data=data)
        raw = canonical(msg).encode()
        reply = server.step(actor, lambda run, who: server.manager, raw, uuid4().hex)
        return envelopes.decode_response(PATH, raw, 200, reply)

    def test_six_actors_share_one_budget_and_event_stream_across_restart(self):
        service = self.bind()
        fixture = TreeFixture()
        for n in range(22):
            if n == 10:
                service = self.bind(False)
            with self.db._transaction() as db:
                state = json.loads(service._tree(db)["state"])
            context = AgentTree.turn_context(state, 22 - n)
            call = fixture.next_call(context)
            if call["tool"] == "pfs_put":
                call["args"]["path"] = call["args"]["path"].lstrip("/")
            result = self.step(service, context["agent"]["id"], n, call["tool"], **call["args"])
            self.assertEqual(result["data"]["checkpoint"], n + 1)
            self.assertEqual(self.export()["remaining"], 21 - n)
            self.assertEqual(self.export()["status"], "pending" if n < 21 else "ready")
        with self.db._transaction() as db:
            state = json.loads(service._tree(db)["state"])
            events = db.execute("SELECT seq,event FROM step_calls ORDER BY seq").fetchall()
        self.assertEqual([r["seq"] for r in events], list(range(1, 23)))
        self.assertEqual({json.loads(r["event"])["agent_id"] for r in events}, set(self.config["actors"]))
        self.assertEqual({a["status"] for a in state["agents"]}, {"completed"})
        self.assertIn("HOLD", state["agents"][0]["result"])
        self.assertEqual(len(state["jobs"]), 1)

    def test_exclusive_workflow_and_exact_admission(self):
        for fields in (dict(goal="changed"), dict(tenant="other"), dict(budget=5), dict(key="other")):
            with self.assertRaises(ControlError):
                self.bind(**fields)
        with self.assertRaises(ControlError):
            self.bind(create=False)
        service = self.bind(actors={"a1": "1" * 64})
        with self.assertRaises(ControlError):
            self.bind(False)
        with self.assertRaises(PermissionError):
            self.step(service, "a1", 0, "spawn_agent", name="Unassigned", task="Inspect")
        with self.assertRaises(ControlError):
            self.db.delegate(OWNER, self.run_id, "new", "goal", PIN, ["complete"])
        with self.assertRaises(ControlError):
            self.db.attempt(OWNER, self.run_id, "end", "complete", "1" * 64)
        self.assertEqual(self.export()["remaining"], 22)

    def test_no_adoption_of_existing_work_or_child(self):
        self.db.attempt(OWNER, self.run_id, "read", "list_agents", "1" * 64)
        child = self.db.delegate(OWNER, self.run_id, "other", GOAL, PIN, ["complete"])
        with self.assertRaises(ControlError):
            self.bind()
        with self.assertRaises(ControlError):
            ControlledSteps(self.path, child["run_id"], PIN, dict(self.config, key="other"), create=True)

    def test_cancelled_child_cannot_complete_review(self):
        service = self.bind()
        self.step(service, "a1", 0, "spawn_agent", name="Capacity", task="Check")
        self.step(service, "a2", 1, "list_agents")
        self.step(service, "a1", 2, "cancel_agent", id="a2")
        reply = self.step(service, "a1", 3, "complete", result="PASS")
        self.assertEqual(reply["data"]["outcome"]["result"], {"status": "incomplete"})
        self.assertEqual((self.export()["state"], self.export()["status"]), ("held", "pending"))
        with self.assertRaises(PermissionError):
            self.step(service, "a1", 4, "complete", result="PASS")

    def test_exhausted_actor_is_held_with_units_left_and_can_recover_last_reply(self):
        service = self.bind()
        for n in range(20):
            last = self.step(service, "a1", n, "list_agents")
        row = self.export()
        self.assertEqual((row["state"], row["remaining"], row["status"]), ("held", 2, "pending"))
        self.assertEqual(self.step(self.bind(False), "a1", 19, "list_agents")["data"], last["data"])
        with self.assertRaises(ControlError):
            self.step(service, "a1", 20, "complete", result="PASS")
        self.assertEqual(self.db.suspend(OWNER, self.run_id)["state"], "suspended")
        with self.assertRaises(PermissionError):
            self.step(service, "a1", 19, "list_agents")

    def test_final_rejection_is_held_and_replay_does_not_charge_again(self):
        run = self.db.submit(OWNER, "short", GOAL, PIN, 1)
        self.run_id = run["run_id"]
        service = self.bind(key="short", budget=1)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "tool_rejected"):
                self.step(service, "a1", 0, "pfs_get", commit="c1")
        row = self.export()
        self.assertEqual((row["state"], row["remaining"], row["status"]), ("held", 0, "pending"))

    def test_two_managers_race_one_turn(self):
        services = self.bind(), self.bind(False)
        barrier = Barrier(2)

        def spawn(service):
            barrier.wait(timeout=5)
            return self.step(service, "a1", 0, "spawn_agent", name="Capacity", task="Check", key="a" * 128)

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(spawn, services)
        self.assertEqual(left["data"], right["data"])
        self.assertNotEqual(left["delivery_id"], right["delivery_id"])
        with self.db._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM step_deliveries").fetchone()[0], 2)
            state = json.loads(services[0]._tree(db)["state"])
            self.assertEqual(len(state["agents"]), 2)
        self.assertEqual(self.export()["remaining"], 21)
        with self.assertRaises(ControlError):
            self.step(services[1], "a1", 0, "spawn_agent", name="Other", task="Check")
        with self.assertRaises(PermissionError):
            self.step(services[1], "a2", 0, "spawn_agent", name="Capacity", task="Check", key="a" * 128)

    def test_late_failure_rolls_back_receipt_tree_and_completion_together(self):
        service = self.bind()
        with self.db._transaction() as db:
            db.execute("""CREATE TRIGGER fail_delivery BEFORE INSERT ON step_deliveries
                          BEGIN SELECT RAISE(ABORT,'unavailable'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.step(service, "a1", 0, "complete", result="HOLD")
        self.assertEqual((self.export()["remaining"], self.export()["status"]), (22, "pending"))
        with self.db._transaction() as db:
            self.assertEqual(service._tree(db)["checkpoint"], 0)
            db.execute("DROP TRIGGER fail_delivery")
        with patch.object(envelopes, "_match", side_effect=envelopes.ProtocolError):
            with self.assertRaises(envelopes.ProtocolError):
                self.step(service, "a1", 0, "complete", result="HOLD")
        self.assertEqual(self.export()["remaining"], 22)
        for _ in range(2):
            self.step(self.bind(False), "a1", 0, "complete", result="HOLD")
            self.assertEqual((self.export()["remaining"], self.export()["status"]), (21, "ready"))

    def test_upgrade_preserves_v1_and_existing_only_cannot_initialize(self):
        path = self.path.with_name("previous.db")
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db, db:
            for statement in run_control._SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA application_id={run_control._APP}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO revisions VALUES ('pilot','review',?,?)", (PIN, '["complete"]'))
            original_hash = sha256(canonical([GOAL, PIN, 22, None, None]).encode()).hexdigest()
            db.execute("""INSERT INTO runs VALUES ('pilot','review',?,?,NULL,0,?,'case',?,
                          '["complete"]',22,'active')""", (self.run_id, self.run_id, PIN, original_hash))
        with self.assertRaises(ControlError):
            ControlledSteps(path, self.run_id, PIN, self.config, create=True)
        control = RunControl(path)
        self.assertEqual(control.submit(OWNER, "case", GOAL, PIN, 22)["run_id"], self.run_id)
        service = ControlledSteps(path, self.run_id, PIN, self.config, create=True)
        self.step(service, "a1", 0, "complete", result="HOLD")
        self.assertEqual(control.export(OWNER, self.run_id)["remaining"], 21)
