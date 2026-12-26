"""Exercise agent-specific links across chat storage and the Console mirror without a cluster."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock
from uuid import uuid4

from pach_harness import chat_pps
from pach_harness.chat_console import Mirror
from pach_harness.chat_store import Chat


TEAM = (
    ("plan", "Coordinator", ["input"]),
    ("s1", "Analyst", ["plan"]),
    ("s2", "Reviewer", ["plan"]),
    ("answer", "Assistant", ["s1", "s2"]),
)
COMMIT = "d" * 32


def team(*, emit, **kwargs):
    for kind, label, parents in TEAM:
        emit("start", kind, dict(label=label, task="Compare approaches.", parents=parents))
        emit("delta", kind, dict(text=label + " output"))
        emit("done", kind, dict(input_tokens=4, output_tokens=2))


def links(cid, payload, verified):
    names = chat_pps.agent_names(cid, json.loads(payload)["nodes"])
    return dict(agents={
        kind: dict(project="pam-chat", pipeline=name, repo=name, path="/agent.json",
                   commit=COMMIT, job=COMMIT, verified=kind in verified)
        for kind, name in names.items()
    })


def verified_team(cid, tid, payload, progress):
    return links(cid, payload, {"plan", "s1", "s2", "answer"})


class AgentLinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.mirror = self.enterContext(closing(Mirror(self.root / "console.db")))
        self.complete = Event()
        self.partial = Event()
        self.pipeline = Mock()

    def post(self, raw):
        snapshot = json.loads(raw)
        self.mirror.update(snapshot)
        turn = snapshot["turn"]
        if turn["status"] == "publishing" and turn["nodes"][1].get("native", {}).get("verified"):
            self.partial.set()
        if turn["status"] in ("completed", "failed"):
            self.complete.set()

    def submit(self, publish, cid=None):
        self.pipeline.publish.side_effect = publish
        self.complete.clear()
        config = dict(local_qwen=True, model="test")
        with closing(Chat(self.root / "chat", config, provider="test", remote=False,
                          runner=team, pipeline=self.pipeline, mirror=self)) as chat:
            request = dict(key=uuid4().hex, conversation_id=cid, prompt="Compare approaches.", mode="team")
            cid = chat.submit(request)["id"]
            self.assertTrue(self.complete.wait(5), chat.detail(cid))
            turns = chat.detail(cid)["turns"]
        self.assertEqual(self.mirror.read(cid)["turns"], turns)
        return turns[-1]

    def test_legacy_aggregate_and_agent_links_coexist_across_restart(self):
        def legacy(cid, tid, payload, progress):
            return dict(project="pam-chat", pipeline="run-" + cid[:16], repo="in-" + cid[:16],
                        path="/turn.json", commit=tid, job=tid)

        first = self.submit(legacy)
        cid = first["conversation_id"]
        self.assertEqual(first["nodes"][-1]["native"]["pipeline"], "run-" + cid[:16])
        self.assertTrue(all("native" not in node for node in first["nodes"][:-1]))
        second = self.submit(verified_team, cid)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["nodes"][0]["parents"], [first["id"] + ":answer"])
        self.assertNotIn("native", second["nodes"][0])
        self.assertNotIn("native", second["nodes"][-1])
        agents = second["nodes"][1:-1]
        self.assertEqual([node["label"] for node in agents], [label for _, label, _ in TEAM])
        for node in agents:
            link = node["native"]
            self.assertRegex(link["pipeline"], rf'^{node["label"].lower()}-{cid[:8]}-[0-9a-f]{{10}}$')
            self.assertEqual(link["repo"], link["pipeline"])
            self.assertEqual(link["path"], "/agent.json")
            self.assertEqual((link["job"], link["commit"]), (COMMIT, COMMIT))
            self.assertTrue(link["verified"])
        self.assertEqual(self.mirror.read(cid)["turns"], [first, second])

    def test_failed_publication_preserves_live_verification_progress(self):
        def publish(cid, tid, payload, progress):
            progress("Coordinator verified.", links(cid, payload, {"plan"}))
            if not self.partial.wait(4):
                raise AssertionError("Missing live update")
            raise chat_pps.PipelineError("Unable to verify specialist job.")

        turn = self.submit(publish)
        self.assertTrue(self.partial.is_set())
        self.assertEqual(turn["status"], "failed")
        self.assertIn("specialist job", turn["error"])
        self.assertEqual(turn["nodes"][-1]["status"], "failed")
        self.assertEqual([node["native"]["verified"] for node in turn["nodes"][1:-1]],
                         [True, False, False, False])
        self.pipeline.publish.assert_called_once()

    def test_publisher_cannot_finish_with_an_unverified_agent(self):
        def incomplete(cid, tid, payload, progress):
            return links(cid, payload, {"plan", "s1", "answer"})

        turn = self.submit(incomplete)
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["nodes"][-1]["status"], "failed")
        self.assertTrue(all("native" not in node for node in turn["nodes"]))

    def test_mirror_rejects_foreign_or_inconsistent_agent_links(self):
        turn = self.submit(verified_team)
        self.assertEqual(turn["status"], "completed")
        cid = turn["conversation_id"]
        packet = dict(id=cid, turn=turn, model="test", title="Compare approaches.", sequence=1)
        swapped = deepcopy(packet)
        analyst, reviewer = swapped["turn"]["nodes"][2:4]
        analyst["native"], reviewer["native"] = reviewer["native"], analyst["native"]
        foreign = deepcopy(packet)
        foreign["id"] = foreign["turn"]["conversation_id"] = ("f" if cid[0] != "f" else "a") + cid[1:]
        other_commit = deepcopy(packet)
        other_commit["turn"]["nodes"][2]["native"].update(commit="b" * 32, job="b" * 32)
        wrong_job = deepcopy(packet)
        wrong_job["turn"]["nodes"][3]["native"]["job"] = "c" * 32
        unverified = deepcopy(packet)
        unverified["turn"]["nodes"][1]["native"]["verified"] = False
        with closing(Mirror(self.root / "fresh.db")) as fresh:
            for case, forged in (("specialist", swapped), ("conversation", foreign), ("commit", other_commit),
                                 ("job", wrong_job), ("verification", unverified)):
                with self.subTest(case=case), self.assertRaises(ValueError):
                    fresh.update(forged)
            self.assertEqual(fresh.read()["conversations"], [])
            fresh.update(packet)
            self.assertEqual(fresh.read(cid)["turns"], [turn])
