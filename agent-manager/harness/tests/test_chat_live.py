"""Exercise real routing, turn persistence and Console snapshots across simulated native jobs."""
from contextlib import closing, contextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import chat_console, chat_live, chat_model
from pach_harness.chat_persistent import _layout
from pach_harness.chat_pps import PipelineError
from pach_harness.chat_store import Chat


class ReplacementDatum(unittest.TestCase):
    def test_acknowledged_record_needs_identical_new_request_and_running_pinned_job(self):
        cid, commit = uuid4().hex, uuid4().hex
        live = chat_live.LiveTurn(Mock(), {"conversation_id": cid}, {}, lambda: None, Mock())
        pps = live.pps
        pps.commit = commit
        pps.specs, _ = _layout(cid, {"assistant"})
        pps.pins = {"assistant": ("2", uuid4().hex)}
        spec = pps.specs["assistant"]
        info = dict(job=dict(id=commit, pipeline=spec["pipeline"]), state="JOB_RUNNING", pipeline_version="2")
        packet, record = {"commit": commit, "prompt": "test"}, {"text": "answer"}
        sent = []

        @contextmanager
        def replacement(c, role, key, check, *, _rebind):
            self.assertEqual((c, role, key, _rebind), (cid, "assistant", commit, False))
            yield incoming, sent.append

        with patch.object(chat_live.chat_bridge, "exchange", replacement):
            for incoming, current, pin in (
                    (dict(packet, prompt="other"), info, pps.pins["assistant"]),
                    (packet, dict(info, state="JOB_SUCCESS"), pps.pins["assistant"]),
                    (packet, dict(info, pipeline_version="1"), pps.pins["assistant"]),
                    (packet, info, ("2", uuid4().hex))):
                pps.p._call.return_value = json.dumps(current)
                with patch.object(pps, "_pin", return_value=pin), self.assertRaises(PipelineError):
                    live._restore("assistant", record, packet, lambda: None)
            self.assertEqual(sent, [])
            with patch.object(pps, "_pin", return_value=pps.pins["assistant"]):
                live._restore("assistant", record, packet, lambda: None)
            self.assertEqual(sent, [record])


class Live(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "chat"
        self.trace, self.packets, self.requests = [], [], []
        self.installed = set()
        self.corrupt = False
        self.abort = lambda: None
        self.enterContext(patch.object(chat_live, "Persistent", return_value=self))
        self.enterContext(patch.object(chat_live.chat_bridge, "exchange", self.exchange))
        self.enterContext(patch("pach_harness.chat_actor.invoke_step", self.actor))
        self.enterContext(patch.object(chat_model.studio_model, "_stream", self.infer))
        self.enterContext(patch.object(chat_model.chat_sandbox, "run_python", self.python))
        config = dict(model="fixture", endpoint="http://127.0.0.1:19001/v1/chat/completions",
                      key="private-fixture", local_llama=True, local_qwen=False)
        self.chat = self.enterContext(closing(Chat(path, config, provider="test", remote=False,
                                                   pipeline=object(), live=True)))

    def start(self, packet, check):
        self.commit = packet["commit"] = uuid4().hex
        self.packets.append(deepcopy(packet))
        self.active = set(packet["active"])
        self.installed.update(self.active)
        _, self.ancestors = _layout(packet["id"], self.installed)
        self.nodes = {}

    @contextmanager
    def exchange(self, cid, role, commit, check):
        self.assertEqual(self.packets[-1]["id"], cid)
        self.assertEqual(self.commit, commit)
        required = self.ancestors[role] & self.active
        outputs = {r: self.nodes[r] for r in required}
        self.trace.append(("receive", role, sorted(outputs)))
        packet = dict(self.packets[-1], outputs=outputs)
        if self.corrupt:
            packet["prompt"] = "unexpected"
        yield packet, lambda data: self.trace.append(("reply", role, data["text"]))

    def verify(self, role, node):
        self.assertEqual(self.trace[-1], ("reply", role, node["text"]))
        self.assertNotIn("native", node)
        self.nodes[role] = node
        self.trace.append(("verified", role))

    def finish(self):
        self.assertEqual(set(self.nodes), self.active)
        self.trace.append(("finished",))

    def actor(self, role, packet, system, context, infer, check):
        from pach_harness.chat_actor import _prepare
        _, messages = _prepare(role, packet, system, context)
        self.assertEqual(self.trace[-1][:2], ("receive", role))
        self.trace.append(("actor", role))
        return infer(messages)

    def infer(self, request, limit, check):
        import json
        self.requests.append(json.loads(request[2])["messages"])
        yield next(self.replies)
        yield dict(input_tokens=8, output_tokens=5)

    def python(self, code, check):
        self.assertEqual(self.trace[-1][:2], ("receive", "sandbox"))
        self.assertEqual(code, "print(42)")
        return dict(stdout="42", stderr="", elapsed_s=.1, exit_code=0)

    def send(self, body):
        result = self.chat.accept(body)
        for _ in range(300):
            turn = self.chat.detail(result["id"])["turns"][-1]
            if turn["status"] in ("completed", "failed"):
                self.assertEqual(turn["id"], result["turn_id"])
                chat_console._validate(dict(id=result["id"], turn=turn, sequence=1, title="Job", model="fixture"))
                return result, turn
            time.sleep(.01)
        self.fail("Turn did not finish")

    def test_single_commit_six_steps_then_same_assistant_and_history(self):
        self.replies = iter(['{"specialists":["Engineer","Tester"]}', "plan", "design", "cases",
                             "print(42)", "Result 42", "Still 42"])
        body = dict(key=uuid4().hex, prompt="Run Python to simulate jobs with workers.",
                    mode="team", conversation_id=None)
        first, turn = self.send(body)
        self.assertEqual(turn["status"], "completed", turn["error"])
        self.assertEqual(len(self.packets), 1)
        self.assertNotIn("private-fixture", str(self.packets))
        self.assertEqual([t[1] for t in self.trace if t[0] == "actor"],
                         ["coordinator", "engineer", "tester", "python", "assistant"])
        self.assertIn(("receive", "tester", ["coordinator"]), self.trace)
        self.assertIn(("receive", "python", ["coordinator", "engineer", "tester"]), self.trace)
        self.assertIn("finish.index(min(finish))", self.requests[4][0]["content"])
        self.assertIn("42", self.requests[5][-1]["content"])
        for index, node in enumerate(turn["nodes"][1:-1], 2):
            self.assertEqual(node["native"]["commit"], self.commit)
            self.assertTrue(node["native"]["verified"])
            partial = dict(turn, nodes=turn["nodes"][:index], status="running")
            chat_console._validate(dict(id=first["id"], turn=partial, sequence=index, title="Job", model="fixture"))
        self.trace.clear()
        _, second = self.send(dict(key=uuid4().hex, mode="direct", prompt="Repeat", conversation_id=first["id"]))
        self.assertEqual(second["status"], "completed", second["error"])
        self.assertEqual(self.trace[0], ("receive", "assistant", []))
        self.assertEqual(self.requests[-1][-2]["content"], "Result 42")
        self.assertEqual(self.chat.accept(body), first)
        self.assertEqual(len(self.packets), 2)
        old, new = (row["nodes"][-2]["native"] for row in (turn, second))
        self.assertEqual(old["pipeline"], new["pipeline"])
        self.assertNotEqual(old["commit"], new["commit"])

    def test_reject_wrong_trigger_without_running_actor(self):
        self.corrupt = True
        stopped = []
        self.abort = lambda: stopped.append(self.commit)
        _, turn = self.send(dict(key=uuid4().hex, mode="direct", prompt="hello", conversation_id=None))
        self.assertEqual(turn["status"], "failed")
        self.assertIn("inputs differ", turn["error"])
        self.assertEqual(self.requests, [])
        self.assertEqual(stopped, [self.commit])
