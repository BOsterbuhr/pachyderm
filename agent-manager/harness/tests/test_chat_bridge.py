"""Offline PPS worker/host tests. No Kubernetes, Docker or model access."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from pach_harness import chat, chat_adapter as wire, chat_bridge as bridge, chat_graph
from pach_harness.chat_pps import PipelineError


CID, TID, COMMIT = "1" * 32, "2" * 32, "3" * 32
ROLE = "assistant"


def _name(cid, role):
    return f"{role}-{cid[:12]}"


def _node(step, text):
    return dict(id=TID + ":" + step, text=text, status="completed")


def _packet(**outputs):
    return dict(id=CID, turn_id=TID, commit=COMMIT, prompt="Synthetic request",
                active=["coordinator", "analyst", "tester", ROLE], outputs=outputs)


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        env = patch.dict(os.environ, PACH_OUTPUT_COMMIT_ID=COMMIT, PACH_JOB_ID=COMMIT,
                         p0_COMMIT=COMMIT, p1_COMMIT=COMMIT)
        env.start()
        self.addCleanup(env.stop)
        naming = patch.object(chat_graph, "live_name", _name, create=True)
        naming.start()
        self.addCleanup(naming.stop)

    def input(self, *packets):
        for i, packet in enumerate(packets):
            folder = self.root / f"p{i}"
            folder.mkdir(exist_ok=True)
            (folder / "turn.json").write_bytes(wire.encode(packet))

    def read(self, name="turn.json"):
        return json.loads((self.out / name).read_bytes())

    def test_spec_is_fixed_and_inputs_are_deterministic(self):
        repo = _name(CID, "in")
        parents = [_name(CID, key) for key in ("tester", "analyst")]
        spec = bridge.spec(repo, parents, ROLE, CID)
        self.assertEqual(spec, bridge.spec(repo, list(reversed(parents)), ROLE, CID))
        self.assertEqual(spec["pipeline"], dict(project=dict(name="pam-chat"), name=_name(CID, ROLE)))
        self.assertFalse(spec.get("autoscaling"))
        self.assertEqual(spec["reprocessSpec"], "every_job")
        self.assertEqual(spec["parallelismSpec"], {"constant": "1"})
        self.assertEqual(spec["datumTries"], "1")
        self.assertEqual(spec["transform"]["cmd"], [
            "/usr/local/bin/python3", "-I", "-S", "-B", "-c", Path(wire.__file__).read_text(), CID, ROLE, "2"])
        self.assertRegex(spec["transform"]["image"], r"^docker.io/library/python@sha256:[0-9a-f]{64}$")
        for i, item in enumerate(spec["input"]["cross"]):
            self.assertEqual(item["pfs"], dict(name=f"p{i}", project="pam-chat", branch="master",
                                               repoType="user", repo=sorted(parents)[i], glob="/turn.json"))
        self.assertEqual(bridge.spec(repo, [repo], ROLE, CID)["input"]["pfs"]["repo"], repo)
        with self.assertRaises(PipelineError):
            bridge.spec(repo, [], ROLE, CID)

    def test_spec_only_jobs_cannot_activate_agents(self):
        for stale_input, stale_packet in ((True, False), (False, True)):
            packet = _packet()
            if stale_packet:
                packet["commit"] = "4" * 32
            self.input(_packet(), packet)
            with patch.dict(os.environ, p1_COMMIT="4" * 32 if stale_input else COMMIT), \
                    patch.object(wire, "serve") as serve:
                wire.run(CID, ROLE, 2, self.root)
                serve.assert_not_called()
                self.assertEqual(self.read(), {"inactive": True})
                self.assertEqual(list(self.out.iterdir()), [self.out / "turn.json"])

    def test_inactive_agent_forwards_data_without_dispatch(self):
        packet = _packet(analyst=_node("s1", "A"))
        self.input(packet)
        with patch.object(wire, "serve") as serve:
            wire.run(CID, "planner", 1, self.root)
            serve.assert_not_called()
        self.assertEqual(self.read(), packet)
        self.assertEqual(list(self.out.iterdir()), [self.out / "turn.json"])

    def test_reject_mixed_turns_conflicting_ancestors_and_invalid_outputs(self):
        one = _packet(analyst=_node("s1", "a"))
        for replacement in [dict(prompt="different"), dict(turn_id="f" * 32), dict(id="f" * 32),
                            dict(outputs={"analyst": _node("s1", "b")}), dict(active=[ROLE, ROLE]),
                            dict(outputs={"planner": _node("s3", "d")}),
                            dict(outputs={ROLE: _node("answer", "already completed")})]:
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                self.input(one, dict(one, **replacement))
                wire.run(CID, ROLE, 2, self.root)
        with patch.dict(os.environ, PACH_JOB_ID="4" * 32), self.assertRaises(ValueError):
            wire.run(CID, ROLE, 2, self.root)
        self.assertFalse(list(self.out.iterdir()))

    @contextmanager
    def worker(self):
        # Reserve one ephemeral loopback listener before starting either thread.
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]

            @contextmanager
            def forward(resource, remote):
                self.assertEqual((resource, remote), ("pod/pps-worker", wire.PORT))
                yield None, port

            def pods(cmd, **kwargs):
                self.assertEqual(cmd[:len(chat._PILOT)], chat._PILOT)
                self.assertIn("pipelineProject=pam-chat,pipelineName=" + _name(CID, ROLE) + ",component=worker", cmd)
                return "pps-old 2000-01-01T00:00:00Z\npps-worker \n"

            with patch.object(wire.socket, "create_server", return_value=server) as bind, \
                    patch.object(chat, "_forward", forward), patch.object(wire, "TIMEOUT", 5), \
                    patch.object(bridge.subprocess, "check_output", side_effect=pods) as poll, \
                    ThreadPoolExecutor(1) as pool:
                future = pool.submit(wire.run, CID, ROLE, 2, self.root)
                yield future
                self.assertEqual(poll.call_count, 1)
                bind.assert_called_once_with(("127.0.0.1", wire.PORT), backlog=1)

    def test_fan_in_persists_one_exact_response_and_digest(self):
        common = _node("plan", "standard")
        left, right = _node("s1", "left"), _node("s2", "right")
        self.input(_packet(coordinator=common, analyst=left), _packet(coordinator=common, tester=right))
        result = _node("answer", "  café 🚲\n$(echo literal data)\n")
        expected = _packet(coordinator=common, analyst=left, tester=right)
        with self.worker() as future:
            with bridge.exchange(CID, ROLE, COMMIT, lambda: None) as (packet, respond):
                self.assertEqual(packet, expected)
                respond(result)
                with self.assertRaises(PipelineError):
                    respond(_node("answer", "second"))
            future.result(timeout=5)
        expected["outputs"][ROLE] = result
        self.assertEqual(expected, self.read())
        self.assertEqual(self.read("agent.json"), result)
        self.assertEqual((self.out / "output.txt").read_bytes(), result["text"].encode())
        digest = "".join(sha256((self.out / f).read_bytes()).hexdigest() + "  " + f + "\n"
                         for f in ("agent.json", "turn.json", "output.txt"))
        self.assertEqual((self.out / "digest.txt").read_text(), digest)

    def test_abandoning_the_turn_aborts_datum(self):
        self.input(_packet(), _packet())
        with self.worker() as future:
            with self.assertRaises(PipelineError):
                with bridge.exchange(CID, ROLE, COMMIT, lambda: None):
                    pass
            with self.assertRaises(EOFError):
                future.result(timeout=5)
        self.assertFalse(list(self.out.iterdir()))

    def test_failed_response_is_never_retried(self):
        self.input(_packet(), _packet())
        with self.worker() as future, patch.object(wire, "write_result", side_effect=OSError):
            with self.assertRaises(PipelineError):
                with bridge.exchange(CID, ROLE, COMMIT, lambda: None) as (_, respond):
                    respond(_node("answer", "one"))
            with self.assertRaises(OSError):
                future.result(timeout=5)

    def test_disconnected_datum_only_rebinds_before_submission_to_identical_inputs(self):
        self.input(_packet(), _packet())
        for changed in (True, False):
            with self.subTest(changed=changed), self.worker() as future:
                offered = []

                @contextmanager
                def replacement(*args, **kwargs):
                    self.assertFalse(kwargs["_rebind"])
                    yield (dict(_packet(), prompt="changed") if changed else _packet()), offered.append

                with patch.object(bridge, "_closed", return_value=True):
                    original = bridge.exchange
                    with patch.object(bridge, "exchange", replacement):
                        if changed:
                            with self.assertRaisesRegex(PipelineError, "input changed"):
                                with original(CID, ROLE, COMMIT, lambda: None) as (_, send):
                                    send(_node("answer", "first"))
                            self.assertEqual(offered, [])
                        else:
                            with original(CID, ROLE, COMMIT, lambda: None) as (_, send):
                                send(_node("answer", "first"))
                                with self.assertRaises(PipelineError):
                                    send(_node("answer", "second"))
                            self.assertEqual(offered, [_node("answer", "first")])
                with self.assertRaises(EOFError):
                    future.result(timeout=5)

    def test_detect_disconnected_socket_without_writing(self):
        a, b = socket.socketpair()
        with a, b:
            self.assertFalse(bridge._closed(a))
            b.close()
            self.assertTrue(bridge._closed(a))

    def test_cancellation_precedes_poll(self):
        def stop():
            raise InterruptedError

        with patch.object(bridge.subprocess, "check_output") as poll, self.assertRaises(InterruptedError):
            with bridge.exchange(CID, ROLE, COMMIT, stop):
                self.fail("cancel ignored")
        poll.assert_not_called()

    def test_invalid_frames_fail_closed(self):
        with self.assertRaises(ValueError):
            wire.decode(b'{"id":"abc", "id":"def"}')
        with self.assertRaises(ValueError):
            wire.encode({"text": "a" * wire.LIMIT})
        left, right = socket.socketpair()
        with left, right:
            for n in (0, wire.LIMIT + 1):
                left.sendall(n.to_bytes(4, "big"))
                with self.assertRaises(ValueError):
                    wire.receive(right, time.monotonic() + 1)
            with self.assertRaises(TimeoutError):
                wire.receive(right, time.monotonic() - 1)
