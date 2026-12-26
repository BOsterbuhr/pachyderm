"""Fault injection for B24. The disposable two-login test exercises real SQL."""
from dataclasses import replace
from unittest import TestCase
from uuid import UUID, uuid4

from pach_harness.native_identity import Principal
from pach_harness.postgres_store import StoreError
from pach_harness.postgres_suspension import Outstanding, PostgresSuspension
from pach_harness.run_control import ControlError

if __package__:
    from .test_postgres_store import CALL, DELIVERY, DIGEST, PAYLOAD, REQUEST, RUN, row, session, store
else:
    from test_postgres_store import CALL, DELIVERY, DIGEST, PAYLOAD, REQUEST, RUN, row, session, store


MANAGER = Principal("control", "alpha", "review", "manager", "robot:control")
APPROVAL, PARENT = uuid4(), uuid4()
BINDING = (REQUEST, DIGEST)


class SuspensionTests(TestCase):
    def test_open_binds_parent_and_result_to_scope(self):
        db = session((uuid4(), PAYLOAD), (RUN,), BINDING)
        tree = PostgresSuspension(store(db))
        self.assertEqual(tree.open(MANAGER, REQUEST, DIGEST, parent=PARENT), RUN)
        self.assertEqual([c.args[1] for c in db.cur.execute.call_args_list if len(c.args) == 2],
                         [(2,), ("alpha", "review", PARENT), (REQUEST, "review", DIGEST, PARENT),
                          ("alpha", "review", RUN)])
        db.commit.assert_called_once()
        bad = session((RUN,), (uuid4(), DIGEST))
        with self.assertRaisesRegex(StoreError, "^conflict$"):
            PostgresSuspension(store(bad)).open(MANAGER, REQUEST, DIGEST)
        bad.rollback.assert_called_once()

    def test_all_changes_require_the_host_manager(self):
        tree = PostgresSuspension(store())
        for principal in (replace(MANAGER, role="observer"), replace(MANAGER, project="other"),
                          replace(MANAGER, tenant="foreign"), None):
            for op, args in ((tree.open, BINDING), (tree.authorize, (RUN, CALL, PAYLOAD, APPROVAL)),
                             (tree.suspend, (RUN,)), (tree.resume, (RUN,))):
                with self.assertRaisesRegex((ControlError, StoreError), "^denied$"):
                    op(principal, *args)
        self.assertEqual(tree.store.connect.call_count, 1)

    def test_bad_handles_rejected_before_database_work(self):
        tree = PostgresSuspension(store())
        for op, args in ((tree.suspend, (str(RUN),)), (tree.resume, (UUID(int=0),)),
                         (tree.open, (REQUEST, "bad")), (tree.authorize, (RUN, CALL, PAYLOAD, None)),
                         (tree.authorize, (RUN, CALL, "X" * 64, APPROVAL))):
            with self.assertRaisesRegex(StoreError, "^invalid$"):
                op(MANAGER, *args)
        self.assertEqual(tree.store.connect.call_count, 1)

    def test_missing_project_binding_cannot_mutate(self):
        for op in ("authorize", "open", "suspend", "resume"):
            db = session(None)
            tree = PostgresSuspension(store(db))
            with self.assertRaisesRegex(StoreError, "^denied$"):
                if op == "open":
                    tree.open(MANAGER, REQUEST, DIGEST, parent=PARENT)
                elif op == "authorize":
                    tree.authorize(MANAGER, RUN, CALL, PAYLOAD, APPROVAL)
                else:
                    getattr(tree, op)(MANAGER, RUN)
            self.assertFalse(any("pam.tree_" in call.args[0] for call in db.cur.execute.call_args_list))
            db.rollback.assert_called_once()

    def test_exact_delivery_and_approval(self):
        db = session(BINDING, (DELIVERY,), row("queued"))
        tree = PostgresSuspension(store(db))
        result = tree.authorize(MANAGER, RUN, CALL, PAYLOAD, APPROVAL)
        self.assertEqual(result.delivery_id, DELIVERY)
        self.assertEqual(db.cur.execute.call_args_list[-2].args[1], (RUN, CALL, PAYLOAD, APPROVAL))
        for bad in (row("revoked"), (PARENT, *row("queued")[1:])):
            db = session(BINDING, (DELIVERY,), bad)
            with self.assertRaisesRegex(StoreError, "^conflict$"):
                PostgresSuspension(store(db)).authorize(MANAGER, RUN, CALL, PAYLOAD, APPROVAL)
            db.rollback.assert_called_once()

    def test_held_members_and_direction(self):
        for op, flag in (("suspend", True), ("resume", False)):
            db = session(BINDING)
            db.cur.fetchall.return_value = [(RUN, DELIVERY, "unknown", "review", "unknown")]
            result = getattr(PostgresSuspension(store(db)), op)(MANAGER, PARENT)
            self.assertEqual(result, (Outstanding(RUN, DELIVERY, "unknown"),))
            self.assertEqual(db.cur.execute.call_args_list[-1].args[1], (PARENT, flag, "alpha"))
            db.commit.assert_called_once()

    def test_malformed_held_results_roll_back(self):
        good = (RUN, DELIVERY, "in_flight", "review", "in_flight")
        for rows in ([good, good], [(*good[:3], "other", "in_flight")],
                     [(*good[:4], "confirmed")], [(RUN, DELIVERY, "leased", "review", "leased")]):
            db = session(BINDING)
            db.cur.fetchall.return_value = rows
            with self.assertRaisesRegex(StoreError, "^refused$"):
                PostgresSuspension(store(db)).suspend(MANAGER, RUN)
            db.rollback.assert_called_once()
            db.commit.assert_not_called()

    def test_lost_reply_does_not_repeat(self):
        db = session(BINDING)
        db.cur.fetchall.return_value = []
        db.commit.side_effect = ConnectionError("private")
        tree = PostgresSuspension(store(db))
        with self.assertRaisesRegex(StoreError, "^unavailable$"):
            tree.suspend(MANAGER, RUN)
        db.commit.assert_called_once()
        self.assertEqual(tree.store.connect.call_count, 2)
