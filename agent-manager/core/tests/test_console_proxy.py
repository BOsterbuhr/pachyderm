"""Simulate the Console handler without opening sockets or reading sessions."""
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("console_proxy", Path(__file__).with_name("console-proxy.py"))
proxy = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", sys.path.copy()):
    spec.loader.exec_module(proxy)


class ConsoleProxyTests(unittest.TestCase):
    def setUp(self):
        self.sessions = {"reviewer": "synthetic-viewer", "peer": "synthetic-peer"}
        self.view = dict(project=proxy.PROJECT, run_id="review", version=26, target_effect="unknown",
                         agents=[{}] * 6, jobs=[{}] * 3, artifacts=[{}] * 6,
                         events=[dict(seq=i, summary="Crème 🐣") for i in range(1, 27)])
        self.current = proxy._cursor(self.view, 26)
        self.prefix = proxy._cursor(self.view, 12)

    def exercise(self, *, legacy=False, require_resume=True, change=None):
        requests = []
        revoke = Mock()

        def connection(*args, **kwargs):
            conn = Mock()

            def request(method, path, headers):
                self.assertEqual((method, path), ("GET", "/agent-manager/v1/reviews/" + proxy.PROJECT))
                user = headers.get("authn-token")
                cursor = headers.get(proxy.CURSOR)
                requests.append((user, cursor, revoke.called))
                fields = {"Cache-Control": "private, no-store"}
                payload = None
                if revoke.called or user != self.sessions["reviewer"]:
                    status = 403
                elif cursor and len(cursor) != len(self.prefix):
                    status = 404
                else:
                    status = 200
                    after = {self.current: 26, self.prefix: 12}.get(cursor, 0)
                    payload = dict(self.view, events=self.view["events"][after:])
                    if not legacy:
                        fields.update({proxy.CURSOR: self.current, proxy.AFTER: str(after)})
                if change:
                    change(len(requests), fields, payload)
                reply = Mock(status=status, getheader=fields.get)
                reply.read.return_value = b"" if payload is None else json.dumps(payload).encode()
                conn.getresponse.return_value = nullcontext(reply)

            conn.request.side_effect = request
            return conn

        with patch.object(proxy, "HTTPConnection", connection):
            proxy._exercise(1, self.sessions, revoke, require_resume=require_resume)
        revoke.assert_called_once_with()
        return requests

    def test_browser_bridge_reconstructs_and_then_denies(self):
        cursors = ("", self.prefix, self.current, self.current)
        messages = iter(dict(poll=i, cursor=c) for i, c in enumerate(cursors, 1))
        sent = []
        deny = Mock()
        resume = Mock(side_effect=lambda cursor, start: dict(self.view, events=self.view["events"][start:]))
        proxy._browser_polls(self.view, resume, deny, lambda: next(messages), sent.append)
        self.assertEqual([x["status"] for x in sent], [200, 200, 200, 403])
        self.assertEqual([x["headers"][proxy.AFTER] for x in sent[:-1]], ["0", "12", "26"])
        self.assertEqual([x["headers"][proxy.CURSOR] for x in sent[:-1]], list(cursors[1:]))
        self.assertEqual([len(x["json"]["events"]) for x in sent[:-1]], [12, 14, 0])
        self.assertEqual(sent[0]["json"]["events"] + sent[1]["json"]["events"], self.view["events"])
        self.assertEqual(sent[-1], dict(status=403, headers={"Cache-Control": "private, no-store"}, body=""))
        self.assertEqual(resume.call_count, 2)
        deny.assert_called_once_with(self.current)

    def test_browser_must_return_exact_prefix_before_backend_read(self):
        calls = Mock()
        messages = iter([dict(poll=1, cursor=""), dict(poll=2, cursor=self.current)])
        with self.assertRaisesRegex(RuntimeError, "unexpected browser request"):
            proxy._browser_polls(self.view, calls, calls, lambda: next(messages), lambda reply: None)
        calls.assert_not_called()
        with self.assertRaises(ValueError):
            proxy._exercise(1, self.sessions, calls, frontend=Path("."))

    def test_default_legacy_and_opt_in(self):
        requests = self.exercise(legacy=True, require_resume=False)
        self.assertEqual(len(requests), 4)
        self.assertTrue(all(cursor is None for _, cursor, _ in requests))
        with self.assertRaises(RuntimeError):
            self.exercise(legacy=True)

    def test_resume_and_denials(self):
        # Independent vector from Node's JSON.stringify and crypto.createHash.
        self.assertEqual(proxy._cursor(self.view, 1),
                         "v1.1.1e8ffb000770beda5f7d5aebf359b76307bbec2709332fc99ce98401c0f3a7ff")
        requests = self.exercise()
        self.assertEqual([row[1] for row in requests[2:5]], [None, self.current, self.prefix])
        self.assertRegex(requests[5][1], r"^v1\.12\.[a-f0-9]{64}$")
        self.assertNotEqual(requests[5][1], self.prefix)
        self.assertEqual(requests[7:10], [(None, self.current, False),
                                          (self.sessions["peer"], self.current, False),
                                          (self.sessions["reviewer"], self.current, True)])

    def test_reject_corrupt_replay_and_denial_leaks(self):
        for case, header, body in (
            (3, {proxy.CURSOR: self.current.upper()}, {}),
            (4, {proxy.AFTER: "026"}, {}),
            (4, {}, {"events": self.view["events"]}),
            (5, {}, {"events": self.view["events"][13:]}),
            (5, {}, {"version": 14}),
            (5, {}, {"artifacts": []}),
            (6, {}, {"events": []}),
            (7, {proxy.AFTER: "0"}, {}),
            (9, {proxy.CURSOR: self.current}, {}),
            (10, {proxy.AFTER: "26"}, {}),
            (10, {"Cache-Control": "private"}, {}),
        ):
            def corrupt(number, fields, payload):
                if number == case:
                    fields.update(header)
                    if body:
                        payload.update(body)

            with self.subTest(case=case), self.assertRaises(RuntimeError):
                self.exercise(change=corrupt)


if __name__ == "__main__":
    unittest.main()
