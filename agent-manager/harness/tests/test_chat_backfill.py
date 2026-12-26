"""Prior turn records remain immutable when adding verified native agent links."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pach_harness.chat_console import Mirror, ingress
from pach_harness.chat_graph import agent_names
from pach_harness.chat_native import Sender
from pach_harness.chat_store import ChatError


class HistoricalLinks(unittest.TestCase):
    def test_authenticated_addition_is_exact_idempotent_and_never_replaces_history(self):
        cid, tid, legacy, job = (char * 32 for char in "abcd")

        def node(key, label, parents):
            return dict(id=tid + ":" + key, label=label, task="test", parents=[tid + ":" + p for p in parents],
                        text=label, status="completed")

        nodes = [node("input", "You", []), node("answer", "Assistant", ["input"])]
        payload = dict(conversation_id=cid, turn_id=tid, model="test", mode="direct", prompt="You", nodes=nodes)
        digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        name = agent_names(cid, nodes)["answer"]
        native = dict(project="pam-chat", pipeline=name, repo=name, commit=job, job=job,
                      path="/agent.json", verified=True)
        meta = dict(id=cid, turn_id=tid, legacy=legacy, digest=digest, agents={"answer": native})
        receipt = node("pipeline", "Native pipeline", ["answer"])
        receipt["native"] = dict(project="pam-chat", pipeline="run-" + cid[:16], repo="in-" + cid[:16],
                                 path="/turn.json", job=legacy, commit=legacy)
        turn = dict(id=tid, conversation_id=cid, mode="direct", prompt="You", nodes=nodes + [receipt],
                    status="completed", created_at=123)
        snapshot = dict(id=cid, sequence=1, title="Test", model="test", turn=turn)
        with TemporaryDirectory() as root:
            path = Path(root) / "mirror.db"
            with ingress(path, "1" * 64, port=0) as server:
                sender = Sender(server.server_port, "1" * 64)
                with self.assertRaises(ChatError):
                    sender.backfill(meta)
                sender.post(json.dumps(snapshot).encode())
                before = server.mirror.read(cid)
                for change in (dict(legacy="e" * 32), dict(digest="f" * 64), dict(agents={}),
                               dict(agents={"answer": native | {"verified": False}})):
                    with self.assertRaises(ChatError):
                        sender.backfill(meta | change)
                with self.assertRaises(ChatError):
                    Sender(server.server_port, "2" * 64).backfill(meta)
                self.assertEqual(server.mirror.read(cid), before)
                sender.backfill(meta)
                sender.backfill(meta)
                with self.assertRaises(ChatError):
                    sender.backfill(meta | dict(agents={"answer": native | dict(commit=tid, job=tid)}))
            with closing(Mirror(path)) as mirror:
                result = mirror.read(cid)
                self.assertEqual(result["turns"][0]["nodes"][1].pop("native"), native)
                self.assertEqual(result, before)
                self.assertEqual(json.loads(mirror.db.execute("SELECT turn FROM events").fetchone()[0]), turn)
