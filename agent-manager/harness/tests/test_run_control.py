"""Synthetic, local-only revision and run control acceptance tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from pach_harness.native_identity import Principal
from pach_harness.run_control import ControlError, RunControl


MANAGER = Principal("a" * 64, "one", "pam-tree", "manager", "robot:manager")
OBSERVER = replace(MANAGER, role="observer", subject="viewer", principal="robot:observer")
PIN, OTHER, PAYLOAD, RESULT = ("1" * 64, "2" * 64, "3" * 64, "4" * 64)
TOOLS = ["complete", "pfs_get", "spawn_agent"]


class RunControlTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "runs.db"
        self.now = 10
        self.manager = RunControl(self.path, clock=lambda: self.now)
        self.peer = RunControl(self.path, clock=lambda: self.now)

    def denied(self, code, fn, *args):
        with self.assertRaisesRegex(ControlError, "^" + code + "$"):
            fn(*args)

    def create(self, budget=12):
        return self.manager.submit(MANAGER, "root", "Review synthetic quota", PIN, budget)["run_id"]

    def race(self, callback):
        barrier = Barrier(2)

        def invoke(client):
            barrier.wait(timeout=5)
            try:
                return callback(client)
            except ControlError as error:
                return str(error)

        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(invoke, [self.manager, self.peer]))

    def finish(self, run):
        client = self.manager
        a = client.attempt(MANAGER, run, "final", "complete", PAYLOAD)["attempt_id"]
        generation = client.claim(MANAGER, run, a, "writer")
        client.publish(MANAGER, run, a, "writer", generation, RESULT)
        return a

    def test_scope_and_redaction_after_restart(self):
        private = "Test-only private goal string"
        run = self.manager.submit(MANAGER, "request", private, PIN, 4)
        other = RunControl(self.path)
        self.assertEqual(run, other.submit(MANAGER, "request", private, PIN, 4))
        self.assertEqual(set(run), {"run_id", "state", "budget", "remaining", "revision"})
        self.assertEqual(other.export(OBSERVER, run["run_id"]), run | {"status": "pending"})
        self.assertNotIn(private.encode(), self.path.read_bytes())
        for goal, pin, budget in ((private, OTHER, 4), (private, PIN, 5), ("changed", PIN, 4)):
            self.denied("conflict", other.submit, MANAGER, "request", goal, pin, budget)
        self.denied("denied", other.revision, MANAGER, OTHER)  # no provisional pin
        different = replace(MANAGER, tenant="two")
        second = other.submit(different, "request", private, PIN, 4)
        self.assertNotEqual(second["run_id"], run["run_id"])

    def test_authentication_scope_and_roles(self):
        run = self.create()
        for p in (None, vars(MANAGER), replace(MANAGER, project="other"),
                  replace(MANAGER, tenant="two"), replace(MANAGER, role="worker")):
            for method in (self.peer.inspect, self.peer.export, self.peer.suspend):
                self.denied("denied", method, p, run)
            self.denied("denied", self.peer.revision, p, PIN)
            self.denied("denied", self.peer.attempt, p, run, "read", "pfs_get", PAYLOAD)
        self.denied("denied", self.peer.inspect, OBSERVER, "0" * 32)
        self.denied("denied", self.peer.register_revision, OBSERVER, OTHER, TOOLS)
        self.denied("denied", self.peer.submit, OBSERVER, "k", "goal", PIN, 5)
        self.denied("denied", self.peer.suspend, OBSERVER, run)

    def test_invalid_inputs_and_permissions(self):
        for bad in (True, 0, 101, 1.5):
            self.denied("invalid", self.manager.submit, MANAGER, "k", "goal", PIN, bad)
        for key, goal, pin in (("bad/path", "goal", PIN), ("key", "é" * 251, PIN),
                               ("key", "\n", PIN), ("key", "goal", "A" * 64)):
            self.denied("invalid", self.manager.submit, MANAGER, key, goal, pin, 1)
        for tools in (["pfs_get"], ["complete", "external"], ["complete"] * 2, "complete"):
            self.denied("invalid", self.manager.register_revision, MANAGER, PIN, tools)
        self.path.chmod(0o644)
        self.denied("invalid", self.create)

    def test_dedicated_versioned_database(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=72")
        self.denied("conflict", RunControl, self.path)
        self.denied("conflict", self.create)
        foreign = self.path.parent / "foreign.db"
        foreign.touch(mode=0o600)
        with closing(sqlite3.connect(foreign)) as db:
            db.execute("CREATE TABLE foreign_data(x)")
        self.denied("conflict", RunControl, foreign)

    def test_intersection_and_immutability(self):
        c = self.manager
        pin = c.register_revision(MANAGER, PIN, TOOLS)
        self.assertEqual(pin, self.peer.register_revision(MANAGER, PIN, TOOLS[::-1]))
        self.assertEqual(pin, self.peer.revision(OBSERVER, PIN))
        self.denied("conflict", c.register_revision, MANAGER, PIN, ["complete"])
        c.register_revision(MANAGER, OTHER, ["complete", "pfs_get", "pps_run"])
        root = self.create()
        args = (MANAGER, root, "child", "check", OTHER, ["complete", "pps_run", "spawn_agent"])
        child = c.delegate(*args)["run_id"]
        self.assertEqual(child, self.peer.delegate(*args)["run_id"])
        self.denied("conflict", c.delegate, *args[:-1], ["complete"])
        for operation in ("pfs_get", "pps_run", "spawn_agent"):
            self.denied("denied", c.attempt, MANAGER, child, "key", operation, PAYLOAD)
        self.denied("denied", c.delegate, MANAGER, child, "grand", "check", PIN, TOOLS)
        with closing(sqlite3.connect(self.path)) as db:
            for sql in ("DELETE FROM revisions", "UPDATE revisions SET scope='[]'",
                        "UPDATE runs SET budget=100"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)

    def test_idempotence_and_worker_race(self):
        root = self.create(2)
        request = (MANAGER, root, "read", "pfs_get", PAYLOAD)
        left, right = self.race(lambda c: c.attempt(*request))
        self.assertEqual(left, right)
        self.assertEqual(self.manager.inspect(OBSERVER, root)["remaining"], 1)
        self.denied("conflict", self.manager.attempt, *request[:-1], RESULT)
        a = left["attempt_id"]
        def worker(client):
            return "one" if client is self.manager else "two"
        results = self.race(lambda c: c.claim(MANAGER, root, a, worker(c)))
        self.assertCountEqual(results, [1, "conflict"])
        owner = ("one", "two")[results.index(1)]
        self.now += 30
        self.denied("conflict", self.manager.publish, MANAGER, root, a, owner, 1, RESULT)
        self.assertEqual(self.peer.claim(MANAGER, root, a, owner), 2)
        for holder, generation in ((owner, 1), ("other", 2)):
            self.denied("conflict", self.manager.publish, MANAGER, root, a, holder, generation, RESULT)
        self.peer.publish(MANAGER, root, a, owner, 2, RESULT)
        self.denied("conflict", self.peer.claim, MANAGER, root, a, owner)
        self.assertEqual(self.manager.inspect(OBSERVER, root)["remaining"], 1)

    def test_shared_budget_race_and_tree_limits(self):
        run = self.create(2)
        child = self.manager.delegate(MANAGER, run, "child", "test", PIN, TOOLS)["run_id"]
        results = self.race(lambda c: c.attempt(MANAGER, run if c is self.manager else child,
                                                "read", "pfs_get", PAYLOAD))
        self.assertEqual(results.count("conflict"), 1)
        self.assertEqual(self.manager.inspect(MANAGER, child)["remaining"], 0)
        self.denied("conflict", self.manager.delegate, MANAGER, run, "other", "test", PIN, TOOLS)
        root = branch = self.manager.submit(MANAGER, "large", "test", PIN, 100)["run_id"]
        for i in range(3):
            branch = self.manager.delegate(MANAGER, branch, str(i), "test", PIN, TOOLS)["run_id"]
        self.denied("conflict", self.manager.delegate, MANAGER, branch, "deep", "test", PIN, TOOLS)
        for i in range(3, 9):
            self.manager.delegate(MANAGER, root, str(i), "test", PIN, TOOLS)
        self.denied("conflict", self.manager.delegate, MANAGER, root, "wide", "test", PIN, TOOLS)

    def test_suspending_parent_fences_active_descendants(self):
        root = self.create()
        c = self.manager
        child = c.delegate(MANAGER, root, "child", "test", PIN, TOOLS)["run_id"]
        leaf = c.delegate(MANAGER, child, "leaf", "test", PIN, TOOLS)["run_id"]
        a = c.attempt(MANAGER, leaf, "k", "pfs_get", PAYLOAD)["attempt_id"]
        g = c.claim(MANAGER, leaf, a, "held")
        self.assertEqual(self.peer.suspend(MANAGER, child), c.suspend(MANAGER, child))
        self.assertEqual(c.inspect(OBSERVER, leaf)["state"], "suspended")
        self.assertEqual(c.inspect(OBSERVER, root)["state"], "active")
        self.denied("conflict", c.publish, MANAGER, leaf, a, "held", g, RESULT)
        self.now += 31
        self.denied("conflict", c.claim, MANAGER, leaf, a, "new")
        self.denied("conflict", c.attempt, MANAGER, leaf, "k", "pfs_get", PAYLOAD)
        self.denied("pending", c.attempt, MANAGER, root, "end", "complete", PAYLOAD)
        self.assertEqual(c.export(OBSERVER, child)["status"], "pending")

    def test_completion_requires_resolved_children_and_receipts(self):
        root = self.create()
        c = self.manager
        child = c.delegate(MANAGER, root, "child", "test", PIN, TOOLS)["run_id"]
        self.denied("pending", c.attempt, MANAGER, root, "final", "complete", PAYLOAD)
        self.finish(child)
        a = c.attempt(MANAGER, root, "read", "pfs_get", PAYLOAD)["attempt_id"]
        self.denied("pending", c.attempt, MANAGER, root, "final", "complete", PAYLOAD)
        c.publish(MANAGER, root, a, "w", c.claim(MANAGER, root, a, "w"), RESULT)
        final = c.attempt(MANAGER, root, "final", "complete", PAYLOAD)
        self.denied("conflict", c.delegate, MANAGER, root, "extra", "test", PIN, TOOLS)
        self.assertEqual(c.export(OBSERVER, root)["status"], "pending")
        self.assertEqual(final["attempt_id"], self.finish(root))
        self.assertEqual(final, self.peer.attempt(MANAGER, root, "final", "complete", PAYLOAD))
        self.assertEqual(self.peer.export(OBSERVER, root)["status"], "ready")
        self.denied("conflict", self.peer.suspend, MANAGER, root)
