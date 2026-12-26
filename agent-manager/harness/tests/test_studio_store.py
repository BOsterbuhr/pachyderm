"""Exercise the Console control plane with only a private directory and fake time."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from pach_harness.studio_store import StudioError, StudioStore


OWNER = "user:operator@example.test"
PEER = "user:peer@example.test"


def definition(**overrides):
    return dict(name="Review", description="", instructions="Summarize", objective="Read the sample",
                model="local", tools=[], repo="", path="", max_tokens=256, timeout_s=60,
                sandbox="isolated", approval=False, interval_min=0) | overrides


class StudioTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "runs.db"
        self.now = 1000.0
        self.open()

    def open(self):
        self.db = StudioStore(self.path, clock=lambda: self.now)
        self.addCleanup(self.db.close)

    def restart(self):
        self.db.close()
        self.open()

    def post(self, route, **params):
        return self.db.mutate(OWNER, route, dict(key=uuid4().hex, **params))

    def agent(self, **params):
        return self.post("/agents", definition=definition(**params))

    def run_agent(self, agent, **params):
        return self.post(f"/agents/{agent['id']}/run", revision=agent["revision"], **params)["id"]

    def action(self, rid, action):
        return self.post(f"/runs/{rid}/{action}")

    def test_retry_after_response_loss_and_take_race(self):
        body = dict(key=uuid4().hex, definition=definition())
        agent = self.db.mutate(OWNER, "/agents", body)
        self.restart()
        self.assertEqual(self.db.mutate(OWNER, "/agents", body), agent)
        with self.assertRaises(StudioError):
            self.db.mutate(OWNER, "/agents", body | {"definition": definition(approval=True)})
        peer = self.db.mutate(PEER, "/agents", body)
        self.assertNotEqual(peer["id"], agent["id"])
        route = f"/agents/{agent['id']}/run"
        call = dict(key=uuid4().hex, revision=1)
        with ThreadPoolExecutor(8) as pool:
            retries = list(pool.map(lambda _: self.db.mutate(OWNER, route, call), range(12)))
            workers = list(pool.map(lambda _: self.db.take(), range(8)))
        self.assertTrue(all(r == retries[0] for r in retries))
        self.assertEqual([r["id"] for r in workers if r], [retries[0]["id"]])
        self.assertEqual(len(self.db.state(OWNER)["runs"]), 1)

    def test_owner_scope_and_no_echo(self):
        agent = self.agent()
        rid = self.run_agent(agent)
        self.assertEqual(self.db.state(PEER), {"runs": [], "agents": []})
        with self.assertRaises(StudioError):
            self.db.detail(PEER, rid)
        for route, params in (
            ("/agents", dict(id=agent["id"], revision=1, definition=definition())),
            (f"/agents/{agent['id']}/run", dict(revision=1)),
            (f"/agents/{agent['id']}/delete", dict(revision=1)),
            (f"/runs/{rid}/rerun", {}), (f"/runs/{rid}/cancel", {}),
        ):
            with self.assertRaises(StudioError) as caught:
                self.db.mutate(PEER, route, dict(key=uuid4().hex, **params))
            self.assertNotIn(agent["id"], str(caught.exception))
            self.assertNotIn(rid, str(caught.exception))
        self.assertEqual(self.db.status(rid), "queued")
        with self.assertRaises(StudioError):
            self.post(f"/runs/{rid}/cancel", owner=PEER)

    def test_exact_fields_and_sandbox(self):
        for bad in (dict(instructions=" "), dict(name="x"*65), dict(description="x"*501),
                    dict(instructions="x"*4001), dict(objective="x"*4001), dict(model="remote"),
                    dict(url="model"), dict(tools=["shell"]), dict(tools=["delegate"]*2),
                    dict(approval=1), dict(max_tokens=127), dict(max_tokens=4097),
                    dict(tools=["delegate"], max_tokens=255), dict(timeout_s=29),
                    dict(timeout_s=1801), dict(interval_min=True), dict(max_tokens=float("nan")), dict(interval_min=43201),
                    dict(tools=["publish"], sandbox="restricted"), dict(sandbox="unsafe"),
                    dict(repo="agent-inputs", path="/sample"), dict(tools=["read"]),
                    dict(tools=["read"], repo="private", path="/input")):
            with self.subTest(bad=bad), self.assertRaises(StudioError):
                self.agent(**bad)
        for bad_path in ("/../file", "/./file", "/text/..", "file", "/", "//secret", "/%2Fpasswd",
                         "/text\n", "/file?", "/wild*", "/file/", "/@other", "/file:token"):
            with self.subTest(bad_path=bad_path), self.assertRaises(StudioError):
                self.agent(tools=["read"], repo="agent-inputs", path=bad_path)
        with self.assertRaises(StudioError):
            self.db.mutate(OWNER, "/agents", dict(key="bad", definition=definition()))
        self.assertEqual(self.db.state(OWNER)["agents"], [])
        self.agent(model="astra", tools=["delegate"], sandbox="restricted")
        self.agent(model="demo", tools=["read"], path="/sample/input.md", repo="agent-inputs")

    def test_immutable_revision_and_rerun_after_delete(self):
        a = self.agent()
        rid = self.run_agent(a, objective="One time task")
        updated = self.post("/agents", id=a["id"], revision=1, definition=definition(name="New"))
        self.assertEqual(updated["revision"], 2)
        with self.assertRaises(StudioError):
            self.run_agent(a)
        with self.assertRaises(StudioError):
            self.post("/agents", id=a["id"], revision=1, definition=definition())
        with self.assertRaises(StudioError):
            self.post(f"/agents/{a['id']}/delete", revision=1)
        self.assertEqual(self.action(rid, "cancel")["definition"]["name"], "Review")
        self.assertEqual(self.post(f"/agents/{a['id']}/delete", revision=2), {"deleted": True})
        self.assertEqual(self.db.state(OWNER)["agents"], [])
        with self.assertRaises(StudioError):
            self.run_agent(updated)
        rerun = self.action(rid, "rerun")
        self.assertEqual(rerun["definition"], definition(objective="One time task"))
        self.assertEqual((rerun["trigger"], rerun["revision"]), ("rerun", 1))
        self.assertNotEqual(rerun["id"], rid)
        self.assertEqual(len(self.db.state(OWNER)["runs"]), 2)

    def test_scheduling_anchors_skips_missed_and_overlapping_slots(self):
        a = self.agent(interval_min=2)
        self.assertEqual(a["next_at"], 1120)
        self.db.tick()
        self.assertIsNone(self.db.take())
        self.now = 1361
        self.restart()
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda _: self.db.tick(), range(5)))
        state = self.db.state(OWNER)
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(state["agents"][0]["next_at"], 1480)
        self.assertEqual(state["runs"][0]["trigger"], "schedule")
        rid = self.db.take()["id"]
        self.now = 1480
        self.db.tick()
        self.assertEqual(len(self.db.state(OWNER)["runs"]), 1)
        self.action(rid, "cancel")
        self.now = 1600
        self.db.tick()
        self.assertEqual(len(self.db.state(OWNER)["runs"]), 2)
        self.action(self.db.take()["id"], "cancel")
        self.post(f"/agents/{a['id']}/delete", revision=1)
        self.now += 86400
        self.db.tick()
        self.assertIsNone(self.db.take())

    def test_edit_resets_schedule_and_disables_future_occurrences(self):
        a = self.agent(interval_min=5)
        self.now += 60
        self.post("/agents", id=a["id"], revision=1, definition=definition(interval_min=1, name="New"))
        self.now += 60
        self.db.tick()
        run = self.db.take()
        self.assertEqual((run["definition"]["name"], run["revision"]), ("New", 2))
        self.action(run["id"], "cancel")
        self.post("/agents", id=a["id"], revision=2, definition=definition())
        self.now += 86400
        self.db.tick()
        self.assertIsNone(self.db.take())

    def test_pause_cancel_and_late_events_are_fenced(self):
        rid = self.run_agent(self.agent(tools=["delegate"]))
        self.action(rid, "pause")
        self.restart()
        self.assertIsNone(self.db.take())
        self.assertEqual(self.action(rid, "resume")["status"], "queued")
        self.assertEqual(self.db.take()["owner"], OWNER)
        self.now += 5
        self.db.emit(rid, "root", "delegate", "Check")
        self.db.emit(rid, "specialist", "output", "Child text")
        self.db.emit(rid, "root", "output", "Partial")
        self.action(rid, "pause")
        self.now += 20
        self.assertFalse(self.db.emit(rid, "specialist", "output", "Late"))
        self.assertFalse(self.db.finish(rid, "completed"))
        self.assertEqual(self.action(rid, "resume")["elapsed_s"], 5)
        self.now += 3
        cancelled = self.action(rid, "cancel")
        self.assertEqual(cancelled["output"], "Partial")
        self.assertEqual(cancelled["elapsed_s"], 8)
        self.assertFalse(self.db.emit(rid, "root", "result", "Late"))
        self.assertFalse(self.db.finish(rid, "failed"))
        self.assertEqual(self.db.status(rid), "cancelled")
        self.restart()
        events = self.db.detail(OWNER, rid)["events"]
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events)+1)))
        self.assertFalse(any(e["message"] == "Late" for e in events))
        self.assertNotIn("events", self.db.state(OWNER)["runs"][0])

    def test_shared_token_limits_and_child_scope(self):
        rid = self.run_agent(self.agent(tools=["delegate"]))
        self.db.take()
        for actor in ("specialist", "root"):
            self.db.emit(rid, actor, "usage", "Used", dict(input_tokens=40, output_tokens=128, cost_usd=0))
        for n in (True, 1, -1):
            with self.assertRaises(StudioError):
                self.db.emit(rid, "root", "usage", "Extra", dict(input_tokens=5, output_tokens=n))
        run = self.db.detail(OWNER, rid)
        self.assertEqual((run["input_tokens"], run["output_tokens"], run["cost_usd"]), (80, 256, 0))
        self.action(rid, "cancel")
        rid = self.run_agent(self.agent())
        self.db.take()
        with self.assertRaises(StudioError):
            self.db.emit(rid, "specialist", "output", "No grant")

    def test_publication_requires_fresh_approval_even_after_rerun(self):
        rid = self.run_agent(self.agent(tools=["publish"], approval=True))
        self.db.take()
        self.assertFalse(self.db.finish(rid, "waiting_approval"))
        self.db.emit(rid, "root", "result", "Draft")
        self.assertFalse(self.db.finish(rid, "publishing"))
        self.assertFalse(self.db.finish(rid, "completed"))
        self.now += 1
        self.assertTrue(self.db.finish(rid, "waiting_approval"))
        self.now += 150
        self.restart()
        self.assertIsNone(self.db.take())
        self.action(rid, "approve")
        self.action(rid, "pause")
        self.restart()
        self.assertEqual(self.action(rid, "resume")["status"], "queued")
        release = self.db.take()
        self.assertTrue(release["approved"])
        self.assertEqual((release["elapsed_s"], release["output"]), (1, "Draft"))
        with self.assertRaises(StudioError):
            self.db.emit(rid, "root", "result", "Substitute")
        self.assertTrue(self.db.finish(rid, "publishing"))
        with self.assertRaises(StudioError):
            self.action(rid, "cancel")
        self.assertFalse(self.db.finish(rid, "publishing"))
        self.db.emit(rid, "root", "pps", "Ready", {"status": "success"})
        self.assertTrue(self.db.finish(rid, "completed"))
        rerun = self.action(rid, "rerun")["id"]
        self.assertFalse(self.db.take()["approved"])
        self.assertFalse(self.db.finish(rerun, "publishing"))
        self.db.emit(rerun, "root", "result", "Other draft")
        self.db.finish(rerun, "waiting_approval")
        self.assertEqual(self.action(rerun, "reject")["status"], "rejected")
        with self.assertRaises(StudioError):
            self.action(rerun, "approve")
        self.assertIsNone(self.db.take())

    def test_restart_fails_interrupted_execution_without_republishing(self):
        for phase in ("running", "paused", "publishing"):
            rid = self.run_agent(self.agent(tools=["publish"], interval_min=1 if phase == "publishing" else 0))
            self.db.take()
            if phase == "paused":
                self.action(rid, "pause")
            if phase == "publishing":
                self.db.emit(rid, "root", "result", "Release")
                self.assertTrue(self.db.finish(rid, "publishing"))
            self.now += 3600
            self.restart()
            self.assertEqual(self.db.status(rid), "failed")
            self.assertEqual(self.db.detail(OWNER, rid)["elapsed_s"], 0)
            self.assertIsNone(self.db.take())
        self.assertIn("unknown", self.db.detail(OWNER, rid)["error"])
        self.now += 3600
        self.db.tick()
        self.assertIsNone(self.db.take())

    def test_cancel_or_publication_exclusive(self):
        rid = self.run_agent(self.agent(tools=["publish"]))
        self.db.take()
        self.db.emit(rid, "root", "result", "Ready")

        def cancel():
            try:
                return self.action(rid, "cancel")["status"] == "cancelled"
            except StudioError:
                return False

        with ThreadPoolExecutor(2) as pool:
            f = pool.submit(cancel)
            g = pool.submit(self.db.finish, rid, "publishing")
            self.assertNotEqual(f.result(), g.result())
            self.assertEqual(self.db.status(rid), "cancelled" if f.result() else "publishing")

    def test_approved_text_without_pfs_and_unknown_cost(self):
        rid = self.run_agent(self.agent(model="astra", approval=True))
        self.db.take()
        self.db.emit(rid, "root", "usage", "Usage", dict(input_tokens=9, output_tokens=2, cost_usd=None))
        self.db.emit(rid, "root", "result", "Answer")
        self.assertTrue(self.db.finish(rid, "waiting_approval"))
        self.action(rid, "approve")
        self.assertIsNone(self.db.take()["cost_usd"])
        self.assertFalse(self.db.finish(rid, "publishing"))
        self.assertTrue(self.db.finish(rid, "completed"))

    def test_singleton_and_unrelated_store(self):
        with self.assertRaises(BlockingIOError):
            StudioStore(self.path)
        self.db.close()
        os.chmod(self.path, 0o644)
        with self.assertRaises(StudioError):
            StudioStore(self.path)
        os.chmod(self.path, 0o600)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA application_id=1")
        with self.assertRaises(StudioError):
            StudioStore(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 1)
