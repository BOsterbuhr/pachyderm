"""Trusted local workers, independent managers, no network or provider calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from pach_harness import envelopes
from pach_harness.controlled_review import ControlledReview
from pach_harness.controlled_steps import ControlledSteps
from pach_harness.host_adapter import VERSION
from pach_harness.manager import canonical
from pach_harness.native_identity import Principal
from pach_harness.run_control import ControlError, RunControl
from pach_harness.tree import AgentTree, TOOLS
from pach_harness.tree_fixture import GOAL, TreeFixture
from pach_harness.turn_lease import TurnLease, VerifiedWorker


OWNER = Principal("synthetic", "pilot", "review", "manager", "robot:owner")
PIN = "a" * 64
CONFIG = dict(schema=1, tenant="pilot", project="review", key="test", goal=GOAL,
              budget=22, actors={f"a{i}": f"{i:064x}" for i in range(1, 7)})


def _verify(service, worker):
    return lambda run, actor: VerifiedWorker(service.manager, worker)


def _message(service, checkpoint, tool, *, call_id=None, **args):
    call = dict(name=tool, arguments=dict(args=args, reason="Synthetic review."))
    data = dict(version=VERSION, checkpoint=checkpoint, run_id=service.run_id, call=call)
    return canonical(dict(version=envelopes.VERSION, operation="step", data=data,
                          call_id=call_id or f"c{checkpoint}")).encode()


def _publish(service, worker, lease, raw):
    delivery = uuid4().hex
    reply = service.step(lease.actor, _verify(service, worker), raw, delivery, lease=lease)
    return envelopes.decode_response("/manager/v1/step", raw, 200, reply)


def _process(path, run_id, worker, channel):
    # Distinct trusted worker identity fixed at process launch. Model data never
    # chooses it. A synthetic shared clock makes the exact expiry edge repeatable.
    with channel:
        service = ControlledSteps(path, run_id, PIN, CONFIG, create=False, leased=True)
        channel.send(os.getpid())
        while True:
            request = channel.recv()
            if request is None:
                return
            now, actor, checkpoint, lease, raw = request
            service.control.clock = time.time if now is None else lambda: now
            try:
                if lease is None:
                    reply = service.claim(actor, _verify(service, worker), checkpoint,
                                          seconds=1 if worker == "original" else 30)
                else:
                    reply = _publish(service, worker, lease, raw)
            except ControlError as error:
                reply = str(error)
            except PermissionError:
                reply = "denied"
            channel.send(reply)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "control.db"
        self.control = RunControl(self.path)
        self.control.register_revision(OWNER, PIN, list(TOOLS))
        self.run_id = self.control.submit(OWNER, "test", GOAL, PIN, CONFIG["budget"])["run_id"]
        self.now = 100
        self.service = self.open(create=True)

    def open(self, *, create=False):
        service = ControlledSteps(self.path, self.run_id, PIN, CONFIG, create=create, leased=True)
        service.control.clock = lambda: self.now
        return service

    def claim(self, checkpoint, actor="a1", worker="alpha"):
        return self.service.claim(actor, _verify(self.service, worker), checkpoint)

    def send(self, lease, tool, *, worker="alpha", **args):
        raw = _message(self.service, lease.checkpoint, tool, **args)
        return _publish(self.service, worker, lease, raw)["data"]["outcome"]["result"]

    def summary(self):
        return self.control.export(OWNER, self.run_id)

    def worker(self, name):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=_process, args=(self.path, self.run_id, name, child))
        process.start()
        child.close()

        def stop():
            with parent:
                if process.is_alive():
                    parent.send(None)
                process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join()
                self.assertEqual(process.exitcode, 0)
                process.close()

        self.addCleanup(stop)
        self.assertTrue(parent.poll(10))
        self.assertEqual(parent.recv(), process.pid)
        self.assertNotEqual(process.pid, os.getpid())
        return parent, process

    def receive(self, channel):
        self.assertTrue(channel.poll(10))
        return channel.recv()

    def test_competing_processes_expiry_takeover_lost_reply_and_parent_suspend(self):
        left, _ = self.worker("left")
        right, _ = self.worker("right")
        for channel in (left, right):
            channel.send((100, "a1", 0, None, None))
        first, second = self.receive(left), self.receive(right)
        if first == "conflict":
            left, right, first, second = right, left, second, first
        self.assertIsInstance(first, TurnLease)
        self.assertEqual(second, "conflict")
        right.send((129, "a1", 0, None, None))
        self.assertEqual(self.receive(right), "conflict")
        right.send((130, "a1", 0, None, None))
        second = self.receive(right)
        self.assertGreater(second.generation, first.generation)
        raw = _message(self.service, 0, "spawn_agent", name="Review", task="Check")
        for grant in (first, second):
            left.send((131, "a1", 0, grant, raw))
            self.assertEqual(self.receive(left), "conflict")
        right.send((131, "a1", 0, second, raw))
        original = self.receive(right)
        right.send((180, "a1", 0, second, raw))
        replay = self.receive(right)
        self.assertEqual(original["data"], replay["data"])
        self.assertNotEqual(original["delivery_id"], replay["delivery_id"])
        self.assertEqual(replay["data"]["outcome"]["result"], {"id": "a2"})
        left.send((180, "a2", 1, None, None))
        child = self.receive(left)
        self.assertEqual(RunControl(self.path).suspend(OWNER, self.run_id)["state"], "suspended")
        left.send((181, "a2", 1, child, _message(self.service, 1, "complete", result="PASS")))
        right.send((181, "a1", 0, second, raw))
        self.assertEqual((self.receive(left), self.receive(right)), ("denied", "denied"))
        with self.assertRaises(ControlError):
            self.open().claim("a2", _verify(self.service, "replacement"), 1)
        self.assertEqual(self.summary()["remaining"], 21)
        with self.control._transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT state FROM turn_leases ORDER BY generation")],
                             ["expired", "committed", "cancelled"])
            self.assertEqual(db.execute("SELECT count(*) FROM step_calls").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM step_deliveries").fetchone()[0], 2)

    def test_real_expiry_after_owner_process_exits_without_publication(self):
        original, process = self.worker("original")
        original.send((None, "a1", 0, None, None))
        old = self.receive(original)
        original.send(None)
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        replacement, _ = self.worker("replacement")
        time.sleep(max(0, old.expires - time.time()) + 0.02)
        replacement.send((None, "a1", 0, None, None))
        new = self.receive(replacement)
        self.assertGreater(new.generation, old.generation)
        raw = _message(self.service, 0, "complete", result="HOLD")
        replacement.send((None, "a1", 0, new, raw))
        self.assertEqual(self.receive(replacement)["data"]["checkpoint"], 1)
        with self.assertRaises(ControlError):
            _publish(self.open(), "original", old, raw)
        self.assertEqual(self.summary()["remaining"], 21)

    def test_real_reader_lock_delays_claim_and_blocks_expired_publication(self):
        service = self.service
        service.control.clock = time.time
        started = Event()

        def submit(grant=None):
            started.set()
            if grant is None:
                return service.claim("a1", _verify(service, "alpha"), 0, seconds=1)
            return _publish(service, "alpha", grant, _message(service, 0, "list_agents"))

        with ThreadPoolExecutor(1) as pool, closing(sqlite3.connect(self.path)) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            grant = None
            for operation in ("claim", "publish"):
                started.clear()
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM runs").fetchall()
                future = pool.submit(submit, grant)
                self.assertTrue(started.wait(2))
                time.sleep(1.1)
                self.assertFalse(future.done())
                released = time.time()
                reader.rollback()
                if operation == "claim":
                    grant = future.result(timeout=5)
                    self.assertGreaterEqual(grant.expires, released + 1)
                else:
                    with self.assertRaises(ControlError):
                        future.result(timeout=5)
        self.assertEqual(self.summary()["remaining"], 22)

    def test_cancelled_grant_cannot_reopen_even_with_trigger_restored(self):
        grant = self.claim(0)
        self.service.cancel(grant, _verify(self.service, "alpha"))
        with self.assertRaises(sqlite3.IntegrityError), self.control._transaction() as db:
            db.execute("UPDATE turn_leases SET state='open'")
        self.corrupt("close_turn_once", "UPDATE turn_leases SET state='open'")
        with self.assertRaises(RuntimeError):
            self.open()
        with self.assertRaises(RuntimeError):
            self.send(grant, "list_agents")

    def corrupt(self, trigger, sql):
        # Simulate a selective restore with intact trigger definitions.
        with self.control._transaction() as db:
            definition = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()[0]
            db.execute("DROP TRIGGER " + trigger)
            db.execute(sql)
            db.execute(definition)

    def test_lost_committed_history_never_resets_generation(self):
        grant = self.claim(0)
        self.send(grant, "list_agents")
        with self.assertRaises(sqlite3.IntegrityError), self.control._transaction() as db:
            db.execute("DELETE FROM turn_leases")
        self.corrupt("retain_turn", "DELETE FROM turn_leases")
        with self.assertRaises(ControlError):
            self.open()
        with self.assertRaises(ControlError):
            self.claim(1)
        with self.assertRaises(ControlError):
            self.summary()

    def test_non_latest_spent_worker_bound_to_checkpoint(self):
        self.send(self.claim(0), "list_agents")
        self.claim(1)
        self.corrupt("close_turn_once", "UPDATE turn_leases SET worker='other' WHERE generation=1")
        with self.assertRaises(RuntimeError):
            self.open()

    def test_inert_same_name_trigger_is_refused(self):
        with self.control._transaction() as db:
            db.execute("DROP TRIGGER fence_turn")
            db.execute("CREATE TRIGGER fence_turn BEFORE INSERT ON step_calls BEGIN SELECT 1; END")
        with self.assertRaises(ControlError):
            self.open()

    def test_admission_no_bypass_and_scope_revocation(self):
        s = self.service
        with self.assertRaises(ControlError):
            ControlledSteps(self.path, self.run_id, PIN, CONFIG, create=False)
        with self.assertRaises(PermissionError):
            self.claim(0, "a2")
        for identity in (s.manager, None, VerifiedWorker(replace(s.manager, project="foreign"), "alpha"),
                         VerifiedWorker(s.manager, "invalid worker")):
            with self.assertRaises(PermissionError):
                s.claim("a1", lambda *_: identity, 0)
        for seconds in (False, 0, 301, float("inf")):
            with self.assertRaises(ControlError):
                s.claim("a1", _verify(s, "alpha"), 0, seconds=seconds)
        lease = self.claim(0)
        raw = _message(s, 0, "list_agents")
        with self.assertRaises(ControlError):
            s.step("a1", _verify(s, "alpha"), raw, uuid4().hex)
        for other in (replace(lease, checkpoint=1), replace(lease, token=uuid4().hex),
                      replace(lease, expires=lease.expires + 1), replace(lease, generation=True)):
            with self.assertRaises(ControlError):
                _publish(s, "alpha", other, raw)
        with self.assertRaises(sqlite3.IntegrityError), self.control._transaction() as db:
            db.execute("""INSERT INTO step_calls(tenant,project,run_id,call_id,actor,request_hash,at)
                          VALUES (?,?,?,'bypass','a1','hash','now')""", s.key)
        _publish(s, "alpha", lease, raw)
        with self.assertRaises(PermissionError):
            s.step("a1", lambda *_: None, raw, uuid4().hex, lease=lease)
        with self.assertRaises(ControlError):
            _publish(s, "beta", lease, raw)
        with self.assertRaises(ControlError):
            self.send(lease, "complete", result="Changed")
        self.assertEqual(self.summary()["remaining"], 21)

    def test_cancel_expire_reject_and_retry_reuse_one_checkpoint(self):
        grant = self.claim(0)
        with self.assertRaises(ControlError):
            self.open().cancel(grant, _verify(self.service, "foreign"))
        self.open().cancel(grant, _verify(self.service, "alpha"))
        with self.assertRaises(ControlError):
            self.send(grant, "list_agents")
        expired = self.claim(0)
        self.now = expired.expires
        with self.assertRaises(ControlError):
            self.send(expired, "list_agents")
        fresh = self.claim(0)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "^tool_rejected$"):
                self.send(fresh, "pfs_get", commit="c1")
        with self.assertRaises(ControlError):
            self.send(fresh, "list_agents", call_id="replacement")
        self.assertEqual(self.summary()["remaining"], 21)
        self.assertEqual(self.send(self.claim(0), "complete", call_id="finish", result="HOLD"),
                         {"status": "completed"})
        self.assertEqual(self.summary()["status"], "ready")

    def test_expiry_during_validation_rolls_back_tree_receipt_and_charge(self):
        grant = self.claim(0)
        raw = _message(self.service, 0, "complete", result="HOLD")

        def expire(*args):
            self.now = grant.expires

        with patch.object(envelopes, "_match", side_effect=expire):
            with self.assertRaises(ControlError):
                _publish(self.service, "alpha", grant, raw)
        self.assertEqual((self.summary()["remaining"], self.summary()["state"]), (22, "active"))
        with self.control._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM step_calls").fetchone()[0], 0)
        self.assertEqual(self.send(self.claim(0), "complete", result="HOLD"), {"status": "completed"})

    def test_cancelled_branch_cannot_be_summarized_as_success(self):
        self.send(self.claim(0), "spawn_agent", name="Capacity", task="Check")
        previous = self.claim(1, "a2")
        self.send(previous, "list_agents")
        self.send(self.claim(2), "cancel_agent", id="a2")
        with self.assertRaises(PermissionError):
            self.send(previous, "list_agents")
        with self.assertRaises(ControlError):
            self.send(previous, "complete", call_id="fake", result="PASS")
        self.assertEqual(self.send(self.claim(3), "complete", result="PASS"), {"status": "incomplete"})
        self.assertEqual((self.summary()["state"], self.summary()["status"]), ("held", "pending"))

    def test_ordinary_sibling_still_works_but_cannot_change_modes(self):
        cfg = dict(CONFIG, key="ordinary")
        other = self.control.submit(OWNER, "ordinary", GOAL, PIN, 22)["run_id"]
        plain = ControlledSteps(self.path, other, PIN, cfg, create=True)
        with self.assertRaises(ControlError):
            ControlledSteps(self.path, other, PIN, cfg, create=False, leased=True)
        raw = _message(plain, 0, "list_agents")
        with self.assertRaises(ControlError):
            plain.step("a1", lambda *_: plain.manager, raw, uuid4().hex, lease=self.claim(0))
        plain.step("a1", lambda *_: plain.manager, raw, uuid4().hex)
        self.assertEqual(self.control.inspect(OWNER, other)["remaining"], 21)
        self.assertEqual(self.summary()["remaining"], 22)

    def test_missing_extension_refuses_leased_restart(self):
        with self.control._transaction() as db:
            db.execute("DROP TRIGGER fence_turn")
        with self.assertRaises(ControlError):
            self.open()
        with self.assertRaises(ControlError):
            self.claim(0)

    def test_six_actor_tree_reopens_between_grant_and_publication(self):
        fixture = TreeFixture()
        for checkpoint in range(22):
            with self.control._transaction() as db:
                state = json.loads(self.service._tree(db)["state"])
            context = AgentTree.turn_context(state, 22 - checkpoint)
            actor = context["agent"]["id"]
            call = fixture.next_call(context)
            if call["tool"] == "pfs_put":
                call["args"]["path"] = call["args"]["path"].lstrip("/")
            grant = self.claim(checkpoint, actor)
            self.service = self.open()
            self.send(grant, call["tool"], **call["args"])
        self.assertEqual((self.summary()["remaining"], self.summary()["status"]), (0, "ready"))
        view = ControlledReview(self.path, "pilot", "review", self.run_id, PIN).read()
        self.assertEqual((len(view["agents"]), len(view["events"])), (6, 22))
        self.assertEqual(len(view["jobs"]), 1)
        self.assertEqual({e["tool"] for e in view["events"]}, set(TOOLS) - {"cancel_agent"})
