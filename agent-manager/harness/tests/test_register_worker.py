"""Exercise the standalone PPS adapter with synthetic packets and no network."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness import register_worker as worker


HOST = "registrar.pam-pilot.svc.cluster.local"
ENV = {
    "PAM_ENDPOINT": f"https://{HOST}:8443", "PAM_TENANT": "tenant-1", "PAM_PROJECT": "pam-demo",
    "PACH_OUTPUT_COMMIT_ID": "1" * 32, "tasks_COMMIT": "1" * 32,
    "PPS_PROJECT_NAME": "pam-demo", "PPS_PIPELINE_NAME": "review-notes",
    "PPS_SPEC_COMMIT": "4" * 32,
    "HTTPS_PROXY": "http://untrusted.invalid", "PACH_TOKEN": "synthetic",
}
TASK = {
    "schema": 1, "tenant": "tenant-1", "project": "pam-demo",
    "dispatch_id": "2" * 32, "attempt_id": "3" * 32,
    "task_sha256": hashlib.sha256(b"synthetic task").hexdigest(),
}


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


BINDING = {
    "schema": 1, "tenant": "tenant-1", "project": "pam-demo",
    "dispatch_id": "2" * 32, "attempt_id": "3" * 32,
    "input_commit": "1" * 32, "spec_commit": "4" * 32,
    "packet_sha256": hashlib.sha256(canonical(TASK)).hexdigest(),
}
RECEIPT = {**BINDING, "reservation_id": "5" * 32}


class RegisterWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        self.task, self.mount, self.out = root / "task.json", root / "pam", root / "out"
        self.mount.mkdir()
        self.out.mkdir()
        self.task.write_bytes(canonical(TASK))
        self.enterContext(patch.multiple(worker, _TASK=self.task, _MOUNT=self.mount, _OUT=self.out))
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.tls = self.enterContext(patch.object(ssl, "SSLContext"))
        self.connect = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.conn = self.connect.return_value
        self.respond(json.dumps(RECEIPT).encode())

    def respond(self, data, status=200, extra_length=0):
        # Use the real HTTP parser, including its behavior on a short read.
        wire = (f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data) + extra_length}\r\n\r\n").encode() + data
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(wire)
        response = http.client.HTTPResponse(sock)
        self.addCleanup(response.close)
        response.begin()
        self.conn.getresponse.return_value = response

    def check_result(self, success):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = worker.main()
        self.assertEqual(result, 0 if success else 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "" if success else "Dispatch registration failed\n")
        expected = {"receipt.json": canonical(RECEIPT)} if success else {}
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, expected)

    def test_authenticated_request_and_exact_receipt(self):
        self.check_result(True)
        self.tls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        context = self.tls.return_value
        context.load_verify_locations.assert_called_once_with(cafile=str(self.mount / "ca.crt"))
        context.load_cert_chain.assert_called_once_with(
            str(self.mount / "tls.crt"), str(self.mount / "tls.key"), password=b"")
        self.connect.assert_called_once_with(HOST, 8443, context=context, timeout=10)
        self.conn.request.assert_called_once_with(
            "POST", "/v1/register", canonical(BINDING), {"Content-Type": "application/json"})
        self.conn.close.assert_called_once()

    def test_invalid_packets_never_connect(self):
        raw = canonical(TASK)
        cases = [
            raw + b"\n", json.dumps(TASK).encode(), raw[:-1] + b',"schema":1}',
            b"[]", b"\xff", b" " * 4097 + raw, canonical({"schema": 1}),
            canonical({**TASK, "endpoint": ENV["PAM_ENDPOINT"]}),
        ]
        for field, value in (
            ("schema", True), ("schema", 1.0), ("schema", 2), ("tenant", "other"),
            ("project", "foreign"), ("dispatch_id", "A" * 32), ("attempt_id", "1" * 31),
            ("task_sha256", "g" * 64), ("task_sha256", "0" * 63),
        ):
            cases.append(canonical({**TASK, field: value}))
        for index, data in enumerate(cases):
            with self.subTest(index=index):
                self.task.write_bytes(data)
                self.check_result(False)
        self.tls.assert_not_called()
        self.connect.assert_not_called()

    def test_invalid_trusted_inputs_never_connect(self):
        for key, value in (
            ("PACH_OUTPUT_COMMIT_ID", "X" * 32), ("tasks_COMMIT", "2" * 32),
            ("PPS_PROJECT_NAME", "foreign"), ("PPS_PIPELINE_NAME", "other"),
            ("PPS_SPEC_COMMIT", "4" * 31), ("PPS_SPEC_COMMIT", "F" * 32),
            ("PPS_SPEC_COMMIT", "4" * 32 + "\n"),
            ("PAM_PROJECT", "x" * 64), ("PAM_TENANT", "-tenant"),
        ):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.task.write_bytes(canonical({**TASK, key[4:].lower(): value})
                                      if key.startswith("PAM_") else canonical(TASK))
                self.check_result(False)
        with patch.dict(os.environ, tasks_COMMIT="X" * 32, PACH_OUTPUT_COMMIT_ID="X" * 32):
            self.task.write_bytes(canonical(TASK))
            self.check_result(False)
        self.connect.assert_not_called()

    def test_missing_native_context_never_uses_fallback(self):
        (self.mount / "spec_commit").write_bytes(b"4" * 32)
        for key in ("PPS_SPEC_COMMIT", "PPS_PROJECT_NAME", "PPS_PIPELINE_NAME",
                    "tasks_COMMIT", "PACH_OUTPUT_COMMIT_ID"):
            with self.subTest(key=key), patch.dict(os.environ, PAM_SPEC_COMMIT="4" * 32):
                del os.environ[key]
                self.check_result(False)
        self.connect.assert_not_called()

    def test_only_cluster_https_endpoints(self):
        for url in (
            f"http://{HOST}:8443", f"https://{HOST}:443", "https://example.com:8443",
            "https://127.0.0.1:8443", f"https://{HOST}.invalid:8443", f"https://user@{HOST}:8443",
            f"https://{HOST}:8443/path", f"https://{HOST}:8443?query", f"https://{HOST}:8443\n",
        ):
            with self.subTest(url=url), patch.dict(os.environ, PAM_ENDPOINT=url):
                self.check_result(False)
        self.connect.assert_not_called()

    def test_missing_client_key_never_connects(self):
        self.tls.return_value.load_cert_chain.side_effect = OSError("private path")
        self.check_result(False)
        self.connect.assert_not_called()

    def test_rejects_invalid_or_unbound_receipts(self):
        raw = canonical(RECEIPT)
        cases = [
            (200, b"{}", 0), (200, raw + b" " * 4097, 0), (200, raw, 1), (200, raw + raw, 0),
            (200, raw[:-1] + b',"schema":1}', 0), (200, canonical(BINDING), 0),
            (200, canonical({**RECEIPT, "extra": 0}), 0),
            (200, canonical({**RECEIPT, "schema": True}), 0),
            (200, canonical({**RECEIPT, "schema": 1.0}), 0),
            (200, canonical({**RECEIPT, "reservation_id": "F" * 32}), 0),
            (302, raw, 0), (201, raw, 0), (503, b"private error", 0),
        ]
        for key, value in BINDING.items():
            if key != "schema":
                cases.append((200, canonical({**RECEIPT, key: "a" * len(value)}), 0))
        for index, (status, body, extra) in enumerate(cases):
            with self.subTest(index=index):
                self.respond(body, status, extra)
                self.check_result(False)
        self.assertEqual(self.conn.request.call_count, len(cases))

    def test_lost_reply_does_not_retry_and_pps_redelivery_reuses_binding(self):
        self.conn.getresponse.side_effect = TimeoutError("private error")
        self.check_result(False)
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()
        self.conn.getresponse.side_effect = None
        # Changing a legacy secret between deliveries cannot change the binding.
        (self.mount / "spec_commit").write_bytes(b"9" * 32)
        self.check_result(True)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(self.conn.request.call_args_list[0], self.conn.request.call_args_list[1])

    def test_failed_atomic_publish_leaves_no_temporary_output(self):
        with patch.object(os, "replace", side_effect=OSError("private path")):
            self.check_result(False)

    def test_isolated_transform_invocation_without_settings_fails_closed(self):
        source = Path(worker.__file__).read_text()
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", source],
                                env={}, capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, b"", b"Dispatch registration failed\n"))
