"""Competing managers use one database, without a shared process or model."""
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from pach_harness.store import Store, TurnBudgetExhausted
from pach_harness.tree import AgentTree, MAX_TURNS


def call(tool, **args):
    return {"tool": tool, "args": args, "reason": "Synthetic review"}


class ManagerTurns(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tree.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def peer(self, tree, code):
        setup = """
import sys
from pach_harness.store import Store
from pach_harness.tree import AgentTree
store = Store(sys.argv[1])
tree = AgentTree(store, sys.argv[2])
class Blocked:
    def next_call(self, context):
        raise AssertionError("Peer entered another owner's turn")
"""
        subprocess.run([sys.executable, "-B", "-S", "-c", setup + code + "\nstore.close()",
                        self.path, tree.run_id], cwd=Path(__file__).resolve().parents[1],
                       check=True, timeout=10)

    def test_peer_cancels_inflight_grandchild_and_preserves_sibling(self):
        tree = AgentTree.create(self.store, "goal", "k", budget=8)
        tree.apply(0, call("spawn_agent", name="Scope", task="Delegate"))
        tree.apply(1, call("spawn_agent", name="Detail", task="Review"))
        tree.apply(2, call("list_agents"))
        tree.apply(3, call("spawn_agent", name="Capacity", task="Independent"))
        tree.apply(4, call("wait_agent", id="a3"))

        def interrupted(context):
            self.assertEqual(context["agent"]["id"], "a3")
            self.peer(tree, """
assert len(tree.run(Blocked())["events"]) == 5
assert store.remaining(tree.run_id) == 2
assert tree.cancel("a2")
assert not tree.cancel("a2")
assert store.remaining(tree.run_id) == 2
""")
            return call("pfs_put", content="late result", path="/report.md")

        model = Mock(next_call=Mock(side_effect=interrupted))
        snapshot = tree.run(model)
        model.next_call.assert_called_once()
        self.assertEqual(snapshot["artifacts"], [])
        self.assertEqual(snapshot["events"][-1]["kind"], "cancel")
        self.assertEqual([a["status"] for a in snapshot["agents"]],
                         ["running", "cancelled", "cancelled", "queued"])
        with closing(Store(self.path)) as restarted:
            tree = AgentTree(restarted, tree.run_id)
            self.assertEqual(tree.context()[1]["agent"]["id"], "a4")
            tree.apply(6, call("complete", result="Sibling finished"))
            tree.apply(7, call("complete", result="PASS"))
            root = tree.snapshot()["agents"][0]
            self.assertEqual(root["status"], "incomplete")
            self.assertNotIn("PASS", root["result"])
            self.assertEqual(restarted.remaining(tree.run_id), 0)

    def test_cancel_waiting_parent_revokes_child_and_is_atomic(self):
        tree = AgentTree.create(self.store, "goal", "k")
        tree.apply(0, call("spawn_agent", name="Scope", task="Review"))
        tree.apply(1, call("list_agents"))
        tree.apply(2, call("wait_agent", id="a2"))
        holder = self.store.acquire(tree.run_id, 3)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                          BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                tree.cancel()
            db.execute("DROP TRIGGER fail_event")
        self.store.require_lease(tree.run_id, 3, holder)
        self.peer(tree, "assert tree.cancel()")
        with self.assertRaises(RuntimeError):
            self.store.renew(tree.run_id, 3, holder)
        with self.assertRaises(RuntimeError):
            tree.apply(3, call("complete", result="late"), lease=holder)
        self.assertEqual(tree.context(), (4, None))
        self.assertFalse(tree.cancel())
        self.assertEqual([a["status"] for a in tree.snapshot()["agents"]],
                         ["cancelled", "cancelled"])

    def test_last_turn_owned_by_another_process_is_not_exhausted_early(self):
        tree = AgentTree.create(self.store, "goal", "k", budget=1)
        with self.store.claim(tree.run_id, 0) as token:
            self.peer(tree, """
assert store.remaining(tree.run_id) == 0
assert tree.run(Blocked())["events"] == []
""")
            tree.apply(0, call("complete", result="done"), lease=token)
        self.assertEqual(tree.snapshot()["agents"][0]["status"], "completed")

    def test_expired_attempt_still_costs_one_shared_turn(self):
        tree = AgentTree.create(self.store, "goal", "k", budget=2)
        tree.apply(0, call("spawn_agent", name="Scope", task="Review"))
        with patch("pach_harness.store.time.time", return_value=100):
            old = self.store.acquire(tree.run_id, 1, duration=1)
        self.peer(tree, """
snapshot = tree.run(Blocked())
assert snapshot["agents"][0]["status"] == "failed"
assert snapshot["agents"][1]["status"] == "cancelled"
assert snapshot["events"][-1]["detail"] == "Shared turn budget exhausted."
""")
        with self.assertRaises(RuntimeError):
            tree.fail(1, lease=old)
        self.assertIsNone(tree.context()[1])
        self.assertEqual(self.store.remaining(tree.run_id), 0)

    def test_budget_is_immutable_and_shared_across_restart(self):
        for budget in (0, True, 1.0, MAX_TURNS + 1):
            with self.assertRaises(ValueError):
                AgentTree.create(self.store, "goal", "k", budget=budget)
        tree = AgentTree.create(self.store, "goal", "k", budget=2)
        tree.apply(0, call("spawn_agent", name="Scope", task="Review"))
        with closing(Store(self.path)) as restarted:
            with self.assertRaises(ValueError):
                AgentTree.create(restarted, "goal", "k", budget=3)
            child = AgentTree.create(restarted, "goal", "k", budget=2)
            self.assertEqual(child.context()[1]["remaining"], 1)
            child.apply(1, call("complete", result="reviewed"))
        with self.assertRaises(TurnBudgetExhausted):
            tree.apply(2, call("complete", result="PASS"))
        model = Mock()
        snapshot = tree.run(model)
        model.next_call.assert_not_called()
        self.assertEqual([a["status"] for a in snapshot["agents"]], ["failed", "completed"])
        self.assertEqual(tree.run(model), snapshot)

    def test_upgrade_counts_prior_turns_and_unfinished_owner(self):
        old = self.path.with_name("legacy.sqlite")
        with closing(sqlite3.connect(old)) as db:
            db.executescript("""
                CREATE TABLE runs(run_id TEXT PRIMARY KEY, request_key, spec, version, state);
                CREATE TABLE events(run_id, seq, at, payload);
                CREATE TABLE tree_leases(run_id TEXT PRIMARY KEY, holder, expires);
                INSERT INTO runs VALUES ('old','key','{"tree_v1":"goal"}',17,'{}');
                INSERT INTO tree_leases VALUES ('old','worker',123);
            """)
        with closing(Store(old)) as upgraded:
            self.assertEqual(upgraded.remaining("old"), MAX_TURNS - 18)
            token = upgraded.acquire("old", 17)
            self.assertIsNotNone(token)
            self.assertEqual(upgraded.remaining("old"), MAX_TURNS - 19)
