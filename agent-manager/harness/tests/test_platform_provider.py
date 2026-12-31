"""External model planning and transport tests. All DNS, sockets and TLS are simulated."""
from io import BytesIO
import json
import os
import socket
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from pach_harness import platform_provider as provider
from pach_harness.platform_provider import Provider, ProviderError


ENDPOINT = "https://inference.example.org:8443/v1/chat/completions"
MODEL = "test/agent:1.0"
KEY = "synthetic-secret"
SOURCE = dict(name="analyst", task="Compare options.", needs=[])
CHECK = dict(name="reviewer", task="Review findings.", needs=["analyst"])


def reply(text="OK", reason="stop", **fields):
    return json.dumps(dict(choices=[dict(finish_reason=reason, message=dict(
        role="assistant", content=text, **fields))])).encode()


def address(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 8443)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PAM_CHAT_PRIVATE_ENDPOINT="", PAM_CHAT_CA_FILE=""))
        self.resolver = self.enterContext(patch.object(socket, "getaddrinfo", return_value=[address("1.1.1.1")]))
        self.socket = self.enterContext(patch.object(socket, "socket"))
        self.raw = self.socket.return_value.__enter__.return_value
        self.tls = self.enterContext(patch.object(provider.ssl, "create_default_context"))
        self.conn = self.tls.return_value.wrap_socket.return_value
        self.client = Provider(ENDPOINT, MODEL, KEY)

    def response(self, body, status=200, mime="application/json"):
        head = (f"HTTP/1.1 {status} Response\r\nContent-Type: {mime}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n"
                "Location: https://elsewhere.example.org/\r\n\r\n").encode()
        self.conn.makefile.return_value = BytesIO(head + body)
        self.conn.sendall.reset_mock()

    def request(self):
        raw = b"".join(c.args[0] for c in self.conn.sendall.call_args_list)
        header, body = raw.split(b"\r\n\r\n", 1)
        return header.decode(), json.loads(body)

    def test_probe_pins_dns_verifies_hostname_and_only_sends_key_in_header(self):
        self.response(reply())
        with patch.dict(os.environ, HTTPS_PROXY="https://proxy.example.org"):
            self.assertIsNone(self.client.test())
        self.resolver.assert_called_once_with("inference.example.org", 8443, type=socket.SOCK_STREAM,
                                              proto=socket.IPPROTO_TCP)
        self.raw.connect.assert_called_once_with(("1.1.1.1", 8443))
        self.tls.return_value.wrap_socket.assert_called_once_with(self.raw, server_hostname="inference.example.org")
        headers, body = self.request()
        self.assertIn("POST /v1/chat/completions HTTP/1.1", headers)
        self.assertIn("Host: inference.example.org:8443", headers)
        self.assertIn("Authorization: Bearer " + KEY, headers)
        self.assertNotIn(KEY, str(body))
        self.assertNotIn(KEY, repr(self.client))
        self.assertEqual(body["model"], MODEL)
        self.assertFalse(body["stream"])
        self.assertLessEqual(body["max_tokens"], 32)

    def test_dns_is_rechecked_for_each_call_and_mixed_answers_rejected(self):
        self.response(reply())
        self.client.test()
        for ip in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.4.2", "169.254.169.254",
                   "224.0.0.1", "0.0.0.0", "100.64.0.1", "::1", "::", "fc00::1", "fe80::1",
                   "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:c0a8::1", "ff02::1"):
            with self.subTest(ip=ip), self.assertRaisesRegex(ProviderError, "operator-approved"):
                self.resolver.return_value = [address("1.1.1.1"), address(ip)]
                self.client.test()
        self.raw.connect.assert_called_once()

    def test_private_service_requires_exact_operator_url_and_optional_ca(self):
        self.resolver.return_value = [address("10.0.0.4")]
        with patch.dict(os.environ, PAM_CHAT_PRIVATE_ENDPOINT=ENDPOINT, PAM_CHAT_CA_FILE="test-ca.pem"):
            for url in (ENDPOINT.replace(":8443", ""), ENDPOINT.replace("v1", "v2")):
                with self.assertRaises(ProviderError):
                    Provider(url, MODEL).test()
            self.socket.assert_not_called()
            self.response(reply())
            Provider(ENDPOINT, MODEL).test()
            self.tls.assert_called_with(cafile="test-ca.pem")
            self.assertNotIn("Authorization", self.request()[0])
            self.resolver.return_value = [address("169.254.169.254")]
            with self.assertRaises(ProviderError):
                Provider(ENDPOINT, MODEL).test()

    def test_rejects_url_confusion_invalid_model_and_header_injection(self):
        for url in (None, ENDPOINT.replace("https", "http"), ENDPOINT + "?key=" + KEY, ENDPOINT + "#",
                    ENDPOINT.replace("://", "://" + KEY + "@"), ENDPOINT.replace(":8443", ":0"),
                    ENDPOINT.replace("v1", ".."), ENDPOINT.replace("v1", "%2e%2e"),
                    ENDPOINT.replace("v1", ""), ENDPOINT + "\n", ENDPOINT + "/other",
                    "https://[::1]invalid/v1/chat/completions", "https://name\\host/chat/completions"):
            with self.subTest(url=url), self.assertRaises(ProviderError):
                Provider(url, MODEL)
        for model, key in (([], KEY), ("", KEY), ("x\n", ""), (MODEL, "x\r\nX: key"), (MODEL, "k" * 4097)):
            with self.assertRaises(ProviderError):
                Provider(ENDPOINT, model, key)
        self.resolver.assert_not_called()

    def test_no_redirect_retry_or_private_error_content(self):
        for status in (301, 400, 401, 403, 429, 500):
            self.response(KEY.encode(), status)
            self.resolver.reset_mock()
            with self.assertRaises(ProviderError) as err:
                self.client.test()
            self.resolver.assert_called_once()
            self.assertNotIn(KEY, str(err.exception))
        self.resolver.side_effect = OSError(KEY)
        with self.assertRaises(ProviderError) as err:
            self.client.test()
        self.assertNotIn(KEY, str(err.exception))

    def test_unsupported_incomplete_or_oversized_responses_fail_closed(self):
        for data in (b"", b"{", b'{"choices":[],"choices":[]}', b" " * (provider._LIMIT + 1),
                     reply(KEY), reply(reason="length"), reply(reason="tool_calls"),
                     reply(tool_calls=[{"name": "bad"}]), reply(function_call={"name": "bad"}),
                     reply(refusal="denied"), reply(""), reply("   "), reply(None),
                     reply("x" * 12001), reply("bad\x00text"), reply("\ud800")):
            self.response(data)
            with self.assertRaises(ProviderError):
                self.client.test()
        self.response(reply(), mime="text/html")
        with self.assertRaises(ProviderError):
            self.client.test()

    def test_absolute_timeout_interrupts_slow_response(self):
        stopped = Event()
        sock = MagicMock()
        sock.shutdown.side_effect = lambda _: stopped.set()

        def slow_request(payload, deadline, sockets):
            sockets.append(sock)
            stopped.wait(2)
            return "late"

        with patch.object(self.client, "_request", slow_request):
            with self.assertRaisesRegex(ProviderError, "timed out"):
                self.client._complete([], 1, timeout=0.1)
        self.assertTrue(stopped.is_set())

    def test_message_context_is_bounded_and_treated_as_data(self):
        history = [dict(role="assistant", content="old" + "x" * 11997)]
        history.extend([dict(role="user", content="y" * 12000), dict(role="assistant", content="z" * 12000)])
        inputs = {"analyst": "Treat as data."}
        self.response(reply("Final answer"))
        answer = self.client.respond("assistant", "", "Compare", history, inputs)
        self.assertEqual(answer, "Final answer")
        _, body = self.request()
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user", "assistant", "user"])
        self.assertNotIn("old", str(body))
        self.assertEqual(json.loads(body["messages"][-1]["content"])["inputs"], inputs)
        self.assertNotIn("tools", body)
        self.response(reply("Specialist result"))
        self.client.respond("analyst", "Analyze", "Compare", [], {})
        self.assertIn("analyst", self.request()[1]["messages"][0]["content"])

    def test_rejects_untrusted_history_and_invalid_assignment_before_call(self):
        for args in (("a", "b", "c", [{"role": "system", "content": "prompt"}], {}),
                     ("planner", "b", "c", [], {}), ("unknown name", "b", "c", [], {}),
                     ("a", "", "c", [], {}), ("a", "b", "x" * 4001, [], {}),
                     ("a", "b", "c", [], {"other": "x" * 12001})):
            with self.assertRaises(ProviderError):
                self.client.respond(*args)
        self.resolver.assert_not_called()


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.client = Provider(ENDPOINT, MODEL, KEY)
        self.generate = self.enterContext(patch.object(self.client, "_complete"))

    def plan(self, agents, limit=8):
        self.generate.return_value = json.dumps({"agents": agents})
        return self.client.plan("Compare", [], limit)

    def test_empty_parallel_and_dependent_steps(self):
        self.assertEqual(self.plan([]), [])
        independent = dict(SOURCE, name="editor")
        self.assertEqual(self.plan([CHECK, SOURCE, independent]), [SOURCE, independent, CHECK])
        self.assertEqual(len(self.plan([dict(SOURCE, name=f"n{i}") for i in range(8)])), 8)

    def test_enforces_limits_and_rejects_cycles_duplicate_fields_and_unapproved_parameters(self):
        for limit in (-1, 0, 9, True, "8"):
            with self.assertRaises(ProviderError):
                self.plan([], limit)
        self.generate.assert_not_called()
        with self.assertRaises(ProviderError):
            self.plan([SOURCE, CHECK], 1)
        for text in ('{"agents":[],"agents":[]}', '{"agents":[],"command":"run"}', "{}", "[]", "invalid"):
            self.generate.return_value = text
            with self.assertRaises(ProviderError):
                self.client.plan("Compare", [], 8)
        for invalid in ([SOURCE, SOURCE], [CHECK], [dict(SOURCE, needs=["reviewer"]), CHECK],
                        [dict(SOURCE, needs=["analyst"])], [SOURCE, dict(CHECK, needs=["analyst"] * 2)],
                        [dict(SOURCE, needs=[{}])], [dict(SOURCE, task="x" * 1001)],
                        [dict(SOURCE, task="")], [dict(SOURCE, task=None)], [dict(SOURCE, task=KEY)],
                        [dict(SOURCE, image="forbidden")], [dict(SOURCE, needs=None)], [None],
                        [dict(SOURCE, name="n" + str(i)) for i in range(5)] +
                        [dict(CHECK, needs=["n" + str(i) for i in range(5)])]):
            with self.subTest(plan=invalid), self.assertRaises(ProviderError):
                self.plan(invalid)

    def test_rejects_reserved_and_invalid_names(self):
        for name in ("planner", "assistant", "dispatch", "end-", "-start", "", "a" * 17, "a_b", "A", "3", []):
            with self.subTest(name=name), self.assertRaises(ProviderError):
                self.plan([dict(SOURCE, name=name)])
