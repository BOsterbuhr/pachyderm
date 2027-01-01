"""Offline Console controls against Manager, journal restarts and native DAG fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest.mock import patch

from pach_harness import platform_model as model
from test_platform_conversations import CONNECTION, ConversationHarness, FIRST


def target(ref):
    return dict(conversation=ref["conversation"], id=ref["id"])


def answer(value):
    return json.dumps(dict(answer=value, memory="remember " + value))


def write(value):
    return json.dumps(dict(tool="write_file", arguments=dict(name="note.txt", text=value)))


class ChatControls(ConversationHarness):
    def setUp(self):
        super().setUp()
        self.revision = self.api("connect", **CONNECTION, autonomous=True)["connection"]["revision"]
        agent = self.api("save_agent", name="scribe", instructions="Keep a note", tool="text")["agent"]
        self.team = [dict(name=agent["name"], revision=agent["revision"])]

    def chat(self, ref):
        return self.api("state", conversation=ref["conversation"])["conversation"]

    def finish(self, ref, replies):
        self.complete.reset_mock()
        self.complete.side_effect = replies
        self.drive()
        turn = self.api("progress", **target(ref))
        self.assertEqual(turn["status"], "completed", turn["error"])
        self.assertEqual(turn["id"], ref["id"])
        self.assertEqual(turn["answer"], replies[-1])
        self.assertNotIn("_checkpoint", turn)
        self.assertNotIn("_templates", turn)
        return turn

    def note(self, value, parent=None):
        ref = self.api("send", message="Store " + value, request_id="note-" + value, agents=self.team,
                       conversation=parent["conversation"] if parent else "")
        self.finish(ref, [write(value), answer(value), "Stored " + value])
        return ref

    def test_forks_use_the_selected_checkpoint_and_keep_independent_native_history(self):
        first = self.note("one")
        selected = self.note("two", first)
        latest = self.note("three", first)
        original = self.chat(latest)
        originals = self.cli.files.copy()
        self.restart()
        self.complete.side_effect = self.infer
        self.revision = self.api("connect", **CONNECTION, autonomous=True)["connection"]["revision"]
        # A changed catalog must not rewrite the user's earlier template.
        updated = self.api("save_agent", **self.team[0], instructions="New instructions", tool="text")["agent"]
        current = [dict(name=updated["name"], revision=updated["revision"])]
        names = {n["pipeline"] for n in original["turns"][-1]["nodes"]}
        for mode, prior in (("branch", "two"), ("replay", "one")):
            with self.subTest(mode=mode):
                args = dict(**target(selected), revision=self.revision, request_id=mode)
                if mode == "branch":
                    args.update(message="Review it", agents=current)
                ref = self.api(mode, **args)
                self.assertNotEqual(ref["conversation"], selected["conversation"])
                self.assertNotEqual(ref["id"], selected["id"])
                self.assertEqual(self.api(mode, **args), ref)
                self.assertEqual(len(self.queued), 1)
                turn = self.finish(ref, [answer(mode), "Done"])
                self.assertEqual(self.api(mode, **args), ref)
                self.assertFalse(self.queued)
                self.assertEqual(turn["message"], args.get("message", "Store two"))
                self.assertEqual(turn["agents"], args.get("agents", self.team))
                chat = self.chat(ref)
                self.assertEqual(chat["source"], dict(**target(selected), mode=mode))
                self.assertEqual(len(chat["turns"]), 1)
                self.assertEqual(chat["memory"]["scribe"], "remember " + mode)
                packet = json.loads(self.complete.call_args_list[0].args[0][-1]["content"])
                self.assertEqual(packet["memory"], "remember " + prior)
                self.assertEqual(packet["task"], "New instructions" if mode == "branch" else "Keep a note")
                history = [msg["content"] for msg in self.complete.call_args.args[0][1:-1]]
                expected = ["Store one", "Stored one"]
                if mode == "branch":
                    expected.extend(["Store two", "Stored two"])
                self.assertEqual(history, expected)
                pipelines = {n["pipeline"] for n in turn["nodes"]}
                self.assertTrue(pipelines.isdisjoint(names))
                names.update(pipelines)
                scribe = turn["nodes"][1]
                file = f'{scribe["pipeline"]}@{scribe["commit"]}:/artifacts/note.txt'
                self.assertEqual(self.cli.files[file], prior.encode())
        self.assertEqual(self.chat(latest), original)
        self.assertTrue(all(self.cli.files[path] == data for path, data in originals.items()))

    def test_replay_of_first_branch_turn_uses_branch_seed_before_edits(self):
        first = self.note("source")
        branch = self.api("branch", **target(first), request_id="branch", revision=self.revision,
                          message="Change it", agents=self.team)
        self.finish(branch, [write("changed"), answer("changed"), "Changed"])
        replay = self.api("replay", **target(branch), request_id="replay", revision=self.revision)
        turn = self.finish(replay, [answer("reviewed"), "Reviewed"])
        scribe = turn["nodes"][1]
        file = f'{scribe["pipeline"]}@{scribe["commit"]}:/artifacts/note.txt'
        self.assertEqual(self.cli.files[file], b"source")
        history = [m["content"] for m in self.complete.call_args.args[0][1:-1]]
        self.assertEqual(history, ["Store source", "Stored source"])

    def test_pre_upgrade_workspace_is_only_available_on_latest_success(self):
        first = self.note("one")
        latest = self.note("two", first)
        state = self.db.load()
        for turn in state["_chats"][first["conversation"]]["turns"]:
            del turn["_checkpoint"]
        self.db.save(state)
        self.restart()
        self.complete.side_effect = self.infer
        revision = self.api("connect", **CONNECTION, autonomous=True)["connection"]["revision"]
        older, newer = self.chat(first)["turns"]
        self.assertFalse(older["can_branch"])
        self.assertTrue(older["can_replay"])
        self.assertTrue(newer["can_branch"])
        self.assertFalse(newer["can_replay"])
        with self.assertRaises(model.Rejected):
            self.api("branch", **target(first), revision=revision, message="Older", request_id="old")
        with self.assertRaises(model.Rejected):
            self.api("replay", **target(latest), revision=revision, request_id="new")
        self.assertFalse(self.queued)

    def test_rejects_stale_or_conflicting_deliveries_before_work(self):
        first = self.note("one")
        args = dict(**target(first), request_id="branch", revision=self.revision, message="Test")
        self.api("save_agent", **self.team[0], instructions="Replacement", tool="text")
        with self.assertRaises(model.Rejected):
            self.api("branch", **args, agents=self.team)
        with self.assertRaises(model.Rejected):
            self.api("branch", **dict(args, revision="stale"))
        with self.assertRaises(model.Rejected):
            self.api("send", agents=self.team, **FIRST)
        self.assertFalse(self.queued)
        ref = self.api("branch", **args)
        with self.assertRaises(model.Rejected):
            self.api("branch", **dict(args, message="Changed"))
        with self.assertRaises(model.Rejected):
            self.api("send", request_id="branch", message="Test")
        with self.assertRaises(model.Rejected):
            self.api("replay", **target(ref), request_id="again", revision=self.revision)
        self.assertEqual(len(self.queued), 1)
        self.finish(ref, ['{"agents":[]}', "Finished"])

    def test_console_only_controls_require_reviewer(self):
        first = self.note("one")
        live = self.api("send", **FIRST)
        args = dict(**target(first), request_id="branch", revision=self.revision)
        restricted = dict(pause=target(live), resume=target(live), progress=target(live),
                          branch=dict(args, message="Test"), replay=args,
                          send=dict(message="Team", agents=self.team, request_id="team"),
                          save_agent=dict(name="other", instructions="Test", tool="text"),
                          delete_agent=self.team[0], use_connection=dict(revision=self.revision),
                          delete_connection=dict(revision=self.revision))
        for action, params in restricted.items():
            with self.subTest(action=action), self.assertRaises(model.Rejected):
                self.manager.api(model.CLIENT, "chat_" + action, params)
        for action in ("pause", "resume", "progress"):
            with self.assertRaises(model.Rejected):
                self.api(action, **dict(target(live), id="0" * 32))
        self.assertEqual(len(self.queued), 1)
        self.assertFalse(self.api("progress", **target(live))["paused"])
        self.finish(live, ['{"agents":[]}', "Finished"])

    def test_robot_cannot_retry_an_explicit_team_and_reviewer_retry_preserves_revision(self):
        first = self.api("send", agents=self.team, **FIRST)
        self.api("cancel", **target(first))
        self.drive()
        self.api("delete_agent", **self.team[0])
        retry = dict(**target(first), request_id="retry")
        with self.assertRaises(model.Rejected):
            self.manager.api(model.CLIENT, "chat_retry", retry)
        self.assertFalse(self.queued)
        second = self.api("retry", **retry, revision=self.revision)
        turn = self.finish(second, [answer("retried"), "Completed"])
        self.assertEqual(turn["retry_of"], first["id"])
        self.assertEqual(turn["agents"], self.team)
        packet = json.loads(self.complete.call_args_list[0].args[0][-1]["content"])
        self.assertEqual(packet["task"], "Keep a note")

    def test_pause_after_model_call_blocks_next_tool_until_resume(self):
        ref = self.api("send", agents=self.team, **FIRST)
        args = target(ref)
        gate = self.manager.chats.gates[ref["id"]]
        blocked = Event()
        wait = gate.wait

        def observe(*a, **kw):
            if not gate.is_set():
                blocked.set()
            return wait(*a, **kw)

        def respond(*a, **kw):
            self.api("pause", **args)
            self.complete.side_effect = [answer("saved"), "Finished"]
            return write("saved")

        self.complete.reset_mock()
        self.complete.side_effect = respond
        with patch.object(gate, "wait", side_effect=observe), ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(self.drive)
            try:
                self.assertTrue(blocked.wait(2))
                turn = self.api("progress", **args)
                self.assertTrue(turn["paused"])
                self.assertTrue(self.api("pause", **args)["paused"])
                self.assertEqual(turn["calls"], 1)
                self.assertNotIn("MCP write_file", repr(turn["events"]))
            finally:
                self.api("resume", **args)
            run.result(timeout=5)
        finished = self.api("progress", **args)
        self.assertEqual(finished["status"], "completed", finished["error"])
        self.assertFalse(finished["paused"])
        self.assertEqual(finished["deadline"], turn["deadline"])
        self.assertEqual(finished["events"].count("scribe · MCP write_file"), 1)
        self.assertEqual(self.complete.call_count, 3)

    def test_cancelling_a_paused_turn_wakes_the_waiter_and_never_starts_pps(self):
        ref = self.api("send", **FIRST)
        args = target(ref)
        self.api("pause", **args)
        gate = self.manager.chats.gates[ref["id"]]
        blocked = Event()
        wait = gate.wait

        def observe(*a, **kw):
            blocked.set()
            return wait(*a, **kw)

        with patch.object(gate, "wait", side_effect=observe), ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(self.drive)
            try:
                self.assertTrue(blocked.wait(2))
            finally:
                self.api("cancel", **args)
            run.result(timeout=5)
        turn = self.api("progress", **args)
        self.assertEqual(turn["status"], "cancelled")
        self.assertFalse(turn["paused"])
        self.assertEqual(turn["calls"], 0)
        self.assertFalse(self.cli.writes)
        self.assertFalse(self.manager.chats.gates)
        with self.assertRaises(model.Rejected):
            self.api("resume", **args)
