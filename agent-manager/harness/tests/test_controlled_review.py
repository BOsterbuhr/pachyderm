"""Read-only projection of one bound run, including unfinished and interrupted reviews."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pach_harness.controlled_review import ControlledReview
from pach_harness.controlled_steps import ControlledSteps
from pach_harness.run_control import RunControl
from pach_harness.tree import AgentTree, TOOLS

if __package__:
    from . import test_controlled_steps as steps
else:
    import test_controlled_steps as steps


class ControlledReviewTests(unittest.TestCase):
    step = steps.ControlledStepsTests.step

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "control.db"
        self.control = RunControl(self.path)
        self.control.register_revision(steps.OWNER, steps.PIN, list(TOOLS))
        self.run_id = self.control.submit(steps.OWNER, "case", steps.GOAL, steps.PIN, 8)["run_id"]
        self.args = (self.path, "pilot", "review", self.run_id, steps.PIN)
        cfg = dict(schema=1, goal=steps.GOAL, key="case", tenant="pilot", project="review",
                   budget=8, actors={"a1": "1" * 64, "a2": "2" * 64})
        with self.assertRaises(PermissionError):
            ControlledReview(*self.args)
        self.service = ControlledSteps(self.path, self.run_id, steps.PIN, cfg, create=True)
        self.view = ControlledReview(*self.args)

    def test_pinned_scope_file_identity_and_cursor(self):
        for index, value in ((1, "other"), (2, "foreign"), (3, "1" * 32), (4, "2" * 64)):
            args = list(self.args)
            args[index] = value
            with self.assertRaises(PermissionError):
                ControlledReview(*args)
        for invalid in (-1, 1, True):
            with self.assertRaises(PermissionError):
                self.view.read(after=invalid)
        self.assertEqual(self.view.read()["version"], 0)
        self.path.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.view.read()
        self.path.chmod(0o600)
        self.path.rename(self.path.with_suffix(".backup"))
        with self.assertRaises(PermissionError):
            self.view.read()
        self.assertFalse(self.path.exists())
        self.path.write_bytes(self.path.with_suffix(".backup").read_bytes())
        self.path.chmod(0o600)
        with self.assertRaises(PermissionError):
            self.view.read()

    def test_rejection_and_replay_are_not_events_or_repeated_operations(self):
        with self.assertRaisesRegex(ValueError, "tool_rejected"):
            self.step(self.service, "a1", 0, "pfs_get", commit="c1")
        for _ in range(2):
            self.step(self.service, "a1", 0, "pfs_put", key="private-id", path="note", content="file-body")
        self.step(self.service, "a1", 1, "pps_run", pipeline="review-notes", commit="c1")
        self.step(self.service, "a1", 2, "complete", result="HOLD")
        before = sha256(self.path.read_bytes()).digest()
        with patch.object(AgentTree, "simulate", side_effect=AssertionError):
            view = self.view.read(after=1)
        self.assertEqual(before, sha256(self.path.read_bytes()).digest())
        self.assertEqual(view["control_state"], "completed")
        self.assertEqual(view["version"], 3)
        self.assertEqual([e["seq"] for e in view["events"]], [2, 3])
        self.assertEqual(view["jobs"][0]["input_commit"], "c1")
        self.assertEqual(view["artifacts"][0]["digest"], sha256(b"file-body").hexdigest())
        for private in ("file-body", "private-id", "history", "receipt", "1" * 64):
            self.assertNotIn(private, json.dumps(view))

    def test_spawn_alone_cannot_establish_completion_or_a_substituted_summary(self):
        self.step(self.service, "a1", 0, "spawn_agent", name="Capacity", task="Check quota")
        self.assertEqual(self.view.read()["agents"][1]["status"], "queued")
        with self.control._transaction() as db:
            original = self.service._tree(db)["state"]
        for both in (False, True):
            state = json.loads(original)
            for agent in state["agents"][0 if both else 1:]:
                agent.update(status="completed", result="Invented conclusion")
            with self.control._transaction() as db:
                db.execute("UPDATE step_trees SET state=?", (json.dumps(state),))
                if both:
                    db.execute("UPDATE runs SET state='completed'")
            with self.assertRaises(PermissionError):
                self.view.read(after=1)
            with self.assertRaises(RuntimeError):
                self.control.export(steps.OWNER, self.run_id)
        with self.control._transaction() as db:
            db.execute("UPDATE step_trees SET state=?", (original,))
            db.execute("UPDATE runs SET state='active'")
            event = json.loads(db.execute("SELECT event FROM step_calls").fetchone()[0])
            event["summary"] = "Replacement"
            db.execute("UPDATE step_calls SET event=?", (json.dumps(event),))
        with self.assertRaises(PermissionError):
            self.view.read(after=1)
        with self.assertRaises(RuntimeError):
            self.step(self.service, "a2", 1, "complete", result="HOLD")

    def test_edited_artifact_job_or_conclusion_cannot_replace_the_committed_result(self):
        self.step(self.service, "a1", 0, "pfs_put", path="file", content="verified")
        self.step(self.service, "a1", 1, "pps_run", pipeline="review-notes", commit="c1")
        self.step(self.service, "a1", 2, "complete", result="HOLD")
        with self.control._transaction() as db:
            original = self.service._tree(db)["state"]
        for table, field in (("artifacts", "digest"), ("jobs", "output_commit"), ("agents", "result")):
            state = json.loads(original)
            state[table][0][field] = "changed"
            with self.control._transaction() as db:
                db.execute("UPDATE step_trees SET state=?", (json.dumps(state),))
            with self.assertRaises(PermissionError):
                self.view.read()

    def test_missing_or_inconsistent_records_deny_even_an_unchanged_poll(self):
        self.step(self.service, "a1", 0, "list_agents")
        self.assertEqual(self.view.read(after=1)["events"], [])
        for sql in ("UPDATE step_calls SET actor='a2'", "UPDATE step_calls SET event='{}'",
                    "UPDATE step_calls SET receipt='{}'", "UPDATE step_calls SET request_hash='different'",
                    "UPDATE step_trees SET checkpoint=2", "UPDATE runs SET state='completed'"):
            before = self.path.read_bytes()
            with self.control._transaction() as db:
                db.execute(sql)
            with self.assertRaisesRegex(PermissionError, "^review_denied$"):
                self.view.read(after=1)
            self.path.write_bytes(before)
