"""Offline provenance checks with synthetic files, no pachd execution."""
import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "fork_binary", Path(__file__).resolve().parents[2] / "ops" / "fork_binary.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

DATA = b"synthetic binary"
DIGEST = hashlib.sha256(DATA).hexdigest()
METADATA = """/dev/stdin: go1.24.2
\tpath\tgithub.com/pachyderm/pachyderm/v2/src/server/cmd/pachd
\tmod\texample\t(devel)
\tbuild\t-trimpath=true
\tbuild\tCGO_ENABLED=0
\tbuild\tGOARCH=arm64
\tbuild\tGOARM64=v8.0
\tbuild\tGOOS=linux
\tbuild\tvcs=git
\tbuild\tvcs.revision=ac6ffec0f923fee34d77838e2ab15c5914d6c078
\tbuild\tvcs.modified=false
\tbuild\tunreported=private
"""


class ForkBinaryTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first, self.second = folder / "first", folder / "second"
        self.first.write_bytes(DATA)
        self.second.write_bytes(DATA)

    def test_measured_build_and_independent_pin(self):
        with patch.object(gate, "_metadata", return_value=METADATA):
            one = gate.describe(self.first)
            self.assertEqual(one, dict(target=gate.TARGET, toolchain="go1.24.2",
                                       settings=gate.EXPECTED, size=len(DATA), sha256=DIGEST))
            self.assertNotIn("private", str(one))
            self.assertNotIn(str(self.first.parent), str(one))
            with self.assertRaises(ValueError):
                gate.compare(self.first, self.second)
            with patch.object(gate, "EXPECTED_SHA256", DIGEST):
                self.assertEqual(gate.compare(self.first, self.second), one)
                self.second.write_bytes(b"different binary")
                with self.assertRaises(ValueError):
                    gate.compare(self.first, self.second)

    def test_missing_duplicate_and_wrong_build_information(self):
        invalid = [
            "", METADATA.replace("go1.24.2", "go1.24.1"),
            METADATA.replace("/pachd\n", "/worker\n"),
            METADATA + "\tpath\tforeign\n", METADATA + "\tbuild\tGOOS=linux\n",
            METADATA + "\tbuild\tmalformed\n",
        ]
        for key, value in gate.EXPECTED.items():
            setting = f"\tbuild\t{key}={value}\n"
            invalid.extend([METADATA.replace(setting, ""), METADATA.replace(setting, setting[:-1] + "x\n")])
        for i, output in enumerate(invalid):
            with self.subTest(case=i), patch.object(gate, "_metadata", return_value=output):
                with self.assertRaisesRegex(ValueError, "^fork_binary_rejected$"):
                    gate.describe(self.first)

    def test_aliases_and_special_files_rejected_before_inspection(self):
        folder = self.first.parent
        (folder / "alias").hardlink_to(self.first)
        (folder / "link").symlink_to(self.second)
        (folder / "empty").touch()
        os.mkfifo(folder / "fifo")
        with patch.object(gate, "_metadata") as inspect:
            for path in (self.first, folder, folder / "alias", folder / "link",
                         folder / "empty", folder / "fifo", folder / "absent"):
                with self.assertRaisesRegex(ValueError, "^fork_binary_comparison_failed$"):
                    gate.compare(self.first, path)
            with patch.object(gate, "_MAX_BINARY", len(DATA) - 1), self.assertRaises(ValueError):
                gate.describe(self.first)
            inspect.assert_not_called()

    def test_substitution_during_inspection(self):
        def replace(stream):
            self.second.replace(self.first)
            return METADATA

        with patch.object(gate, "_metadata", side_effect=replace), self.assertRaises(ValueError):
            gate.describe(self.first)

    def test_inspector_failures_are_bounded(self):
        # Exercise the real timeout, output limit and cleanup with a local
        # Python stub in place of the Go tool. Never execute the fixture.
        spawn = subprocess.Popen
        for code in ("import time; time.sleep(10)", "print('x'*4096)", "raise SystemExit(1)"):
            def stub(command, **options):
                self.assertEqual(command, ["go", "version", "-m", "/dev/stdin"])
                self.assertEqual(options["env"]["GOPROXY"], "off")
                self.assertEqual(options["stderr"], subprocess.DEVNULL)
                return spawn([sys.executable, "-I", "-B", "-S", "-c", code], **options)

            with patch.object(gate.subprocess, "Popen", stub), patch.object(gate, "_TIMEOUT", 0.4), \
                    patch.object(gate, "_MAX_METADATA", 1024), self.assertRaisesRegex(ValueError, "^fork_binary_rejected$"):
                gate.describe(self.first)


if __name__ == "__main__":
    unittest.main()
