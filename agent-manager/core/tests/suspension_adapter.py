"""B24 manager API checks on the private disposable PostgreSQL test socket."""
from dataclasses import replace
from unittest import TestCase
from uuid import uuid4

from pach_harness.native_identity import Principal
from pach_harness.postgres_store import PostgresStore, StoreError
from pach_harness.postgres_suspension import Outstanding, PostgresSuspension
from pach_harness.run_control import ControlError


def exercise(connect):
    check = TestCase()
    manager = Principal("controller", "alpha", "pam-tree-api", "manager", "robot:manager")
    revision, payload, receipt = "a" * 64, "b" * 64, "c" * 64

    def controller(principal=manager):
        login = {"alpha": "tenant_a", "beta": "tenant_b"}[principal.tenant]
        return PostgresSuspension(PostgresStore(principal.tenant, principal.project, lambda: connect(login)))

    tree = controller()
    key = uuid4()
    root = tree.open(manager, key, revision)
    check.assertEqual(controller().open(manager, key, revision), root)
    left = tree.open(manager, uuid4(), revision, parent=root)
    right = tree.open(manager, uuid4(), revision, parent=root)
    leaf = tree.open(manager, uuid4(), revision, parent=left)

    # Neither a correct tenant with the wrong project nor the other login
    # gets to report, suspend, attach to or authorize this run.
    for foreign in (replace(manager, project="pam-other"), replace(manager, tenant="beta")):
        other = controller(foreign)
        for operation, args, kw in ((other.open, (uuid4(), revision), {"parent": root}),
                                    (other.authorize, (leaf, uuid4(), payload, uuid4()), {}),
                                    (other.suspend, (root,), {}), (other.resume, (leaf,), {})):
            with check.assertRaisesRegex(StoreError, "^denied$"):
                operation(foreign, *args, **kw)
    with check.assertRaises(ControlError):
        tree.suspend(replace(manager, role="observer"), left)

    grant = (leaf, uuid4(), payload, uuid4())
    first = tree.authorize(manager, *grant)
    check.assertEqual(controller().authorize(manager, *grant), first)
    sibling = tree.authorize(manager, right, uuid4(), payload, uuid4())
    check.assertEqual(tree.suspend(manager, leaf), ())
    check.assertEqual(controller().suspend(manager, left), ())
    check.assertEqual(controller().resume(manager, left), ())
    check.assertEqual(tree.store.inspect(first.delivery_id).state, "revoked")
    check.assertEqual([d.delivery_id for d in tree.store.search("pending")], [sibling.delivery_id])
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        tree.authorize(manager, leaf, uuid4(), payload, uuid4())
    check.assertEqual(tree.store.dispatch(sibling.delivery_id, uuid4(), lambda _: receipt).state, "confirmed")
    check.assertEqual(controller().resume(manager, leaf), ())
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        tree.authorize(manager, *grant)
    sent = []
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        tree.store.dispatch(first.delivery_id, uuid4(), lambda _: sent.append("stale"))
    check.assertFalse(sent)

    # A worker crossed the durable begin boundary. Suspension must list
    # the potential effect even if the simulated reply never arrives.
    fresh = tree.authorize(manager, leaf, uuid4(), payload, uuid4())
    pending = tree.authorize(manager, left, uuid4(), payload, uuid4())

    def lose_reply(item):
        sent.append((item.delivery_id, controller().suspend(manager, root)))
        raise TimeoutError

    check.assertEqual(tree.store.dispatch(fresh.delivery_id, uuid4(), lose_reply).state, "unknown")
    check.assertEqual(sent, [(fresh.delivery_id, (Outstanding(leaf, fresh.delivery_id, "in_flight"),))])
    check.assertEqual(tree.store.inspect(pending.delivery_id).state, "revoked")
    unresolved = (Outstanding(leaf, fresh.delivery_id, "unknown"),)
    check.assertEqual(controller().suspend(manager, root), unresolved)
    check.assertEqual(controller().resume(manager, root), unresolved)
    check.assertFalse(tree.store.search("pending"))
    check.assertEqual([d.delivery_id for d in tree.store.search("held")], [fresh.delivery_id])
    with check.assertRaisesRegex(StoreError, "^conflict$"):
        tree.store.dispatch(fresh.delivery_id, uuid4(), lose_reply)
    check.assertEqual(len(sent), 1)
    print("manager subtree adapter verified")
