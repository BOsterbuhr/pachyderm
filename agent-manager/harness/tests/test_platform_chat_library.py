"""Offline tests for the reviewer library, with Manager's actual transaction boundary."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, RLock
import unittest
from unittest.mock import patch

from pach_harness import platform_model as model
from pach_harness.platform_chat_library import Library
from pach_harness.platform_provider import Provider, ProviderError
from pach_harness.platform_service import Manager, public
from test_platform_service import FakeJournal


PROFILE = dict(name="Example", model="small", max_agents=4, endpoint="https://one.example.org/v1/chat/completions")
SECRET = "synthetic-test-credential"
AGENT = dict(name="writer", instructions="Create a written summary.", tool="write_file")
LIMITS = dict(autonomous=True, max_agents=3, code=True, steps=3)


def ref(agent):
    return dict(name=agent["name"], revision=agent["revision"])


class Store:
    change = Manager.change

    def __init__(self, db):
        self.journal = db
        self.state = db.load()
        self.lock = RLock()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeJournal()
        self.probe = self.enterContext(patch.object(Provider, "test"))
        self.mounted = SECRET
        self.restart()

    def mount(self, settings):
        model._check(self.mounted and settings["endpoint"] == PROFILE["endpoint"]
                     and settings["model"] == PROFILE["model"], "Missing pin.")
        return self.mounted

    def restart(self):
        self.store = Store(self.db)
        self.library = Library(self.store, Provider, self.mount)
        self.db.save(self.store.state)

    def connect(self, **kwargs):
        return self.library.connect(dict(PROFILE, **kwargs))["connection"]

    def apply(self, action, item):
        return self.library.manage("chat_" + action, dict(revision=item["revision"]))

    def test_legacy_connection_adopted_without_retesting_or_downgrading(self):
        legacy = dict(PROFILE, authenticated=True, mounted=True, revision="a" * 32)
        self.db.save(dict(model.seed(), _chat_connection=legacy))
        self.restart()
        view = self.library.view()
        self.assertEqual(view["connections"], [view["connection"]])
        self.assertEqual(view["connection"], dict(legacy, ready=True, stream=False,
                                                  input_price=None, output_price=None))
        self.assertNotIn(SECRET, self.db.data)
        self.assertNotIn(SECRET, repr(view))
        self.assertNotIn(PROFILE["endpoint"], repr(public(self.store.state)))
        self.mounted = ""
        self.restart()
        self.assertIsNone(self.library.provider)
        self.assertFalse(self.library.view()["connection"]["ready"])
        with self.assertRaises(model.Rejected):
            self.apply("use_connection", legacy)
        self.probe.assert_not_called()

    def test_switch_and_disconnect_clear_typed_keys_without_changing_running_clients(self):
        first = self.connect(api_key=SECRET, stream=True, input_price=0, output_price=1.25)
        original = self.library.provider
        second = self.connect(name="Other", model="large")
        self.assertIsNot(original, self.library.provider)
        self.assertEqual(self.apply("use_connection", first)["connection"], first)
        self.assertIs(original, self.library.provider)
        with self.assertRaises(model.Rejected):
            self.apply("disconnect", second)
        self.apply("disconnect", first)
        self.assertIsNone(self.library.provider)
        self.assertIsNone(self.library.view()["connection"])
        self.assertFalse(self.library.view()["connections"][0]["ready"])
        with self.assertRaises(model.Rejected):
            self.apply("use_connection", first)
        self.apply("use_connection", second)
        self.assertEqual(self.library.provider._model, "large")
        self.assertEqual(original._model, "small")
        self.assertNotIn(SECRET, self.db.data)
        self.assertNotIn(SECRET, repr(self.library.view()))

    def test_restart_restores_mounted_and_anonymous_but_requires_inline_credential(self):
        private = self.connect(name="Private", api_key=SECRET)
        mounted = self.connect(name="Operator", mounted=True)
        anonymous = self.connect(name="Anonymous")
        self.restart()
        self.assertEqual(self.library.view()["connection"], anonymous)
        with self.assertRaises(model.Rejected):
            self.apply("use_connection", private)
        self.assertEqual(self.library.view()["connection"], anonymous)
        self.apply("use_connection", mounted)
        self.assertEqual(self.library.view()["connection"], mounted)
        self.apply("delete_connection", private)
        self.assertEqual(self.library.view()["connection"], mounted)
        self.apply("delete_connection", mounted)
        self.assertIsNone(self.library.provider)
        self.restart()
        self.assertEqual(self.library.view()["connections"], [anonymous])
        self.assertIsNone(self.library.view()["connection"])

    def test_stale_tab_cannot_create_over_or_replace_a_changed_profile(self):
        first = self.connect(revision=None)
        second = self.connect(revision=first["revision"], model="updated")
        client = self.library.provider
        for stale in (None, first["revision"]):
            with self.assertRaises(model.Rejected):
                self.connect(revision=stale, model="stale")
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.library.view()["connections"], [second])
        self.assertIs(self.library.provider, client)
        legacy = self.connect(model="legacy")
        self.assertEqual(self.library.view()["connections"], [legacy])

    def test_overwrite_rejects_stale_revisions_and_does_not_mutate_returned_data(self):
        first = self.connect(autonomous=True, models={"writer": "small"})
        first["models"]["writer"] = "tampered"
        self.assertEqual(self.library.view()["connection"]["models"]["writer"], "small")
        second = self.connect(revision=first["revision"], model="new")
        self.assertNotEqual(first["revision"], second["revision"])
        old_client = self.library.provider
        for action in ("use_connection", "delete_connection", "disconnect"):
            with self.assertRaises(model.Rejected):
                self.apply(action, first)
        with self.assertRaises(model.Rejected):
            self.connect(revision=first["revision"])
        self.probe.side_effect = ProviderError("Probe failed")
        with self.assertRaises(model.Rejected):
            self.connect()
        self.assertIs(self.library.provider, old_client)
        self.assertEqual(self.library.view()["connections"], [second])

    def test_bad_pricing_keys_and_tools_never_reach_provider(self):
        for fields in (dict(stream=1), dict(input_price=2), dict(input_price=0, output_price=True),
                       dict(input_price="1", output_price=2), dict(input_price=float("nan"), output_price=2),
                       dict(input_price=-1, output_price=0), dict(input_price=1, output_price=float("inf")),
                       dict(api_key=SECRET, name=SECRET), dict(api_key=SECRET, mounted=True),
                       dict(mounted=True, model="other"), dict(mounted=True, endpoint="https://other.invalid"),
                       dict(mounted=True, autonomous=True, models={"writer": "new-model"}),
                       dict(api_key=SECRET, autonomous=True, models={"writer": SECRET}), dict(unknown=SECRET)):
            with self.subTest(fields=fields), self.assertRaises(model.Rejected):
                self.connect(**fields)
        self.probe.assert_not_called()
        self.assertNotIn(SECRET, self.db.data)
        self.assertEqual(self.library.view()["connections"], [])

    def test_slow_probe_serializes_connection_writes_without_holding_manager_lock(self):
        first = self.connect()
        started, release = Event(), Event()

        def wait():
            started.set()
            self.assertTrue(release.wait(3))

        self.probe.side_effect = wait
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.connect, name="Second")
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(self.store.lock.acquire(timeout=1))
                self.store.lock.release()
                with self.assertRaises(model.Rejected):
                    self.apply("disconnect", first)
                with self.assertRaises(model.Rejected):
                    self.connect()
                self.library.manage("chat_save_agent", AGENT)
            finally:
                release.set()
            self.assertEqual(task.result()["name"], "Second")
        self.assertEqual(self.library.view()["agents"][-1]["name"], "writer")

    def test_team_selection_is_ordered_detached_and_revision_pinned(self):
        custom = self.library.manage("chat_save_agent", AGENT)["agent"]
        self.restart()
        reviewers = [a for a in self.library.view()["agents"] if a["name"] == "reviewer"]
        reviewer, = reviewers
        selected = self.library.select([ref(custom), ref(reviewer)], LIMITS)
        self.assertEqual(selected, [custom, reviewer])
        changed = self.library.manage("chat_save_agent", dict(AGENT, revision=custom["revision"],
                                                              instructions="New instructions"))["agent"]
        self.assertNotEqual(changed["revision"], custom["revision"])
        self.assertEqual(selected[0]["instructions"], AGENT["instructions"])
        for action, payload in (("chat_save_agent", AGENT), ("chat_save_agent", dict(AGENT, **ref(custom))),
                                ("chat_delete_agent", ref(custom)), ("chat_delete_agent", ref(reviewer)),
                                ("chat_save_agent", dict(AGENT, **ref(reviewer)))):
            with self.assertRaises(model.Rejected):
                self.library.manage(action, payload)
        with self.assertRaises(model.Rejected):
            self.library.select([ref(custom)], LIMITS)
        self.library.manage("chat_delete_agent", ref(changed))
        with self.assertRaises(model.Rejected):
            self.library.select([ref(changed)], LIMITS)

    def test_agent_policy_enforced_before_planning(self):
        for fields in (dict(name="planner"), dict(name="Uppercase"), dict(name="a-"), dict(name=["x"]),
                       dict(tool="pachctl"), dict(instructions=""), dict(instructions="x" * 1001), dict(api_key=SECRET)):
            with self.assertRaises(model.Rejected):
                self.library.manage("chat_save_agent", dict(AGENT, **fields))
        agents = {a["name"]: ref(a) for a in self.library.view()["agents"]}
        code, text = agents["analyst"], agents["editor"]
        self.assertEqual(self.library.select([], dict(LIMITS, autonomous=False)), [])
        for team, limits in (([code], dict(code=False)), ([code], dict(steps=1)), ([text], dict(autonomous=False)),
                             ([code, text], dict(max_agents=1)), ([text, text], {}), ([dict(text, tool="text")], {}),
                             ([dict(code, revision="changed")], {}), (None, {})):
            with self.assertRaises(model.Rejected):
                self.library.select(team, dict(LIMITS, **limits))
        self.assertNotIn(SECRET, self.db.data)
