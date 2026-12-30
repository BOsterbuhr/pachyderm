"""Exercise real pipes with short-lived local stand-ins, without a cluster or credentials."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from pach_harness.pachctl_runner import CommandError, run


def child(source, *args, data=b"", timeout=5):
    return run(sys.executable, ["-I", "-S", "-c", source, *args], data, timeout=timeout)


class PachctlRunnerTests(unittest.TestCase):
    def test_operator_environment_literal_arguments_and_binary_io(self):
        source = """
import os, sys
assert os.environ["PACH_CONFIG"] == "fixture-profile"
assert sys.argv[1:] == ["two words", "$(echo expanded)", "foo;bar"]
sys.stdout.buffer.write(sys.stdin.buffer.read())
"""
        data = bytes(range(256)) * 128
        with patch.dict(os.environ, PACH_CONFIG="fixture-profile"):
            self.assertEqual(child(source, "two words", "$(echo expanded)", "foo;bar", data=data), data)
        self.assertEqual(child("import sys; assert sys.stdin.buffer.read() == b''"), b"")

    def test_large_stderr_does_not_block_either_other_pipe(self):
        source = """
import sys
sys.stderr.buffer.write(b"ignored" * 300000)
sys.stdout.buffer.write(b"x" * 32760)
sys.stdout.buffer.flush()
assert sys.stdin.buffer.read() == b"z" * 1048576
sys.stdout.buffer.write(b"finished")
"""
        self.assertEqual(child(source, data=b"z" * (1 << 20)), b"x" * 32760 + b"finished")

    def test_nonzero_exit_discards_stdout_and_sanitizes_diagnostics(self):
        source = """
import sys
print("private output")
print("private user " + sys.argv[1], file=sys.stderr)
sys.exit(3)
"""
        for diagnostic, category in (
            ("rpc error: code = PermissionDenied", "permission denied"),
            ("repo already exists", "already exists"),
            ("unknown flag --private", "invalid arguments"),
            ("resource not found", "not found"),
            ("connection refused", "connection failed"),
            ("private diagnostic", "pachctl failed"),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(CommandError, category) as raised:
                child(source, diagnostic, data=b"sensitive" * 100000)
            self.assertNotIn("private", str(raised.exception))
            self.assertNotIn("sensitive", str(raised.exception))

    def test_oversized_output_stops_a_writer_without_replaying(self):
        source = """
import sys, time
with open(sys.argv[1], 'ab') as record:
    record.write(b'called')
sys.stdout.buffer.write(b'x' * 32769)
sys.stdout.buffer.flush()
time.sleep(60)
"""
        with TemporaryDirectory() as home:
            marker = Path(home) / "invocations"
            with self.assertRaisesRegex(CommandError, "32 KiB.*uncertain"):
                child(source, str(marker))
            self.assertEqual(marker.read_bytes(), b"called")

    def test_deadline_bounds_blocked_input_output_and_process_exit(self):
        for source in ("import time; time.sleep(60)",
                       "import os, time; os.close(1); os.close(2); time.sleep(60)",
                       "import os\nwhile True: os.write(2, b'noisy' * 1000)"):
            with self.subTest(source=source):
                start = time.monotonic()
                with self.assertRaisesRegex(CommandError, "timed out.*uncertain"):
                    child(source, data=b"" if "os.close" in source else b"x" * (1 << 20), timeout=0.25)
                self.assertLess(time.monotonic() - start, 4)

    def test_early_close_cannot_claim_delivery_of_unwritten_input(self):
        with self.assertRaisesRegex(CommandError, "closed its input early"):
            child("import os; os.close(0)", data=b"x" * (1 << 20))

    def test_launch_rejection_never_includes_executable_or_argument(self):
        for binary in ("private", "/does-not-exist/private", sys.executable):
            with self.subTest(binary=binary), self.assertRaises(CommandError) as raised:
                run(binary, ["private\x00argument"] if binary == sys.executable else [], b"")
            self.assertNotIn("private", str(raised.exception))
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaisesRegex(CommandError, "positive timeout"):
                child("pass", timeout=timeout)
