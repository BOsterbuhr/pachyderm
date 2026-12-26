"""Test isolation, cleanup and proof parsing without starting Docker or compiling Go."""
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "native_checks", Path(__file__).resolve().parents[2] / "ops" / "isolated-auth.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def passed(case):
    return f"=== RUN   {case}\n--- PASS: {case} (1.00s)\nPASS\n".encode()


class EvidenceTests(unittest.TestCase):
    def test_specific_case_only(self):
        first, second = runner.TESTS[:2]
        runner.verify_output(passed(first), first)
        for raw in (b"", b"PASS\n", passed(second), passed(first) * 2,
                    passed(first).replace(b"PASS:", b"SKIP:"),
                    passed(first).replace(b"PASS:", b"FAIL:"),
                    b"  --- SKIP: part\n" + passed(first), passed(first) + b"FAIL\n"):
            with self.assertRaises(ValueError):
                runner.verify_output(raw, first)

    def test_error_reporting_is_bounded(self):
        with patch.object(runner, "run", side_effect=subprocess.CalledProcessError(
                1, ["command", "private"], output=b"private")), patch("sys.argv", ["probe", "--checkout", "."]):
            with redirect_stdout(StringIO()) as log:
                self.assertEqual(runner.main(), 1)
            self.assertEqual(json.loads(log.getvalue()), {
                "status": "blocked", "reason": "native_tests_or_cleanup_unverified"})

    def test_refuses_uncommitted_source(self):
        with patch.object(runner, "call", side_effect=[b"b" * 40, b"?? local-file"]) as call:
            with self.assertRaisesRegex(ValueError, "unclean_source"):
                runner.run(Path("."))
            self.assertEqual(call.call_count, 2)


class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test"
        self.path.write_bytes(b"test suite")
        self.current = b""
        self.cid = "c" * 64
        self.removed = []
        self.failure = None
        self.runs = []
        self.enterContext(patch.object(runner, "call", side_effect=self.docker))

    def docker(self, *args, **options):
        self.assertEqual(args[:3], runner.DOCKER)
        if args[3] == "run":
            for flag in ("--rm", "--read-only", "--network=none", "--cap-drop=ALL", "--pull=never",
                         "--log-driver=none", "--security-opt=no-new-privileges", "--user=1000:0"):
                self.assertIn(flag, args)
            self.assertFalse(set(args) & {"--mount", "--privileged", "-v", "-p", "--env-file"})
            self.assertEqual(args[-6:-2], (runner.IMAGE, "-c", runner.SCRIPT, "native"))
            self.assertRegex(args[-1], "^[0-9a-f]{32}$")
            self.assertEqual(options["stdin"].read(), b"test suite")
            self.assertNotIn("env", options)
            Path(args[args.index("--cidfile") + 1]).write_text(self.cid)
            self.label = args[args.index("--label") + 1]
            self.runs.append((args[-1], self.label))
            if self.failure:
                raise self.failure
            return passed(args[-2])
        if args[3] == "ps":
            self.assertEqual(args[-1], "label=" + self.label)
            return self.current
        self.assertEqual(args[3:], ("rm", "--force", self.cid))
        self.removed.append(args[-1])
        self.current = b""
        return b""

    def test_separate_test_containers_and_database_ids(self):
        for case in runner.TESTS:
            runner.isolated(self.path, case)
        self.assertEqual(set(runner.TESTS), {"TestRestrictedFileReader", "TestRestrictedS3FileReader",
                                            "TestMetadataFlagOff", "TestRestrictedCommitSetWait"})
        self.assertEqual(len(self.runs), len(runner.TESTS))
        for field in (0, 1):
            self.assertEqual(len({run[field] for run in self.runs}), len(runner.TESTS))
        self.assertFalse(self.removed)

    def test_timeout_cleans_only_our_container(self):
        self.failure = subprocess.TimeoutExpired(["docker"], 1)
        self.current = self.cid.encode()
        with self.assertRaises(subprocess.TimeoutExpired):
            runner.isolated(self.path, runner.TESTS[0])
        self.assertEqual(self.removed, [self.cid])

    def test_unrelated_container_never_removed(self):
        self.current = b"d" * 64
        with self.assertRaisesRegex(ValueError, "cleanup_unconfirmed"):
            runner.isolated(self.path, runner.TESTS[0])
        self.assertFalse(self.removed)

    def test_reject_arbitrary_cases_before_launch(self):
        with self.assertRaises(ValueError):
            runner.isolated(self.path, "TestOther")
        self.assertFalse(self.runs)


if __name__ == "__main__":
    unittest.main()
