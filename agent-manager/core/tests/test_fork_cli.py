"""Synthetic CLI build checks. Neither the Go tool nor pachctl runs here."""
from contextlib import redirect_stdout
from hashlib import sha256
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("fork_cli", ROOT / "ops" / "fork_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
REPORT = json.loads((ROOT / "evidence" / "fork-cli.json").read_text())
VERSION = REPORT["version"]
DATA = b"synthetic CLI"
DIGEST = sha256(DATA).hexdigest()
METADATA = f"""/dev/stdin: go1.24.2
\tpath\tgithub.com/pachyderm/pachyderm/v2/src/server/cmd/pachctl
\tbuild\t-trimpath=true
\tbuild\tCGO_ENABLED=0
\tbuild\tGOARCH=arm64
\tbuild\tGOARM64=v8.0
\tbuild\tGOOS=darwin
\tbuild\tvcs=git
\tbuild\tvcs.revision={cli.binary.REVISION}
\tbuild\tvcs.time={VERSION["build_date"]}
\tbuild\tvcs.modified=false
"""


class ForkCLITests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b = root / "one", root / "two"
        self.a.write_bytes(DATA)
        self.b.write_bytes(DATA)
        self.meta = self.enterContext(patch.object(cli.binary, "_metadata", return_value=METADATA))
        self.run = self.enterContext(patch.object(cli.subprocess, "run"))
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(VERSION).encode(), b"")

    def test_observer_pin_and_evidence_agree(self):
        self.assertEqual(cli._pin(), REPORT["sha256"])
        with self.assertRaises(ValueError):
            cli.qualify(self.a, self.b)
        self.meta.assert_not_called()
        self.run.assert_not_called()
        with patch.object(cli.binary, "REVISION", "wrong"), self.assertRaises(ValueError):
            cli._pin()

    def test_private_verified_copy_and_report(self):
        def probe(args, **options):
            path = Path(args[0])
            self.assertEqual(args[1:], ["version", "--client-only", "--raw"])
            self.assertEqual(path.read_bytes(), DATA)
            self.assertNotIn(path.parent, (self.a.parent, self.b.parent))
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o500)
            self.assertEqual(options, dict(cwd=path.parent, stdin=subprocess.DEVNULL, capture_output=True,
                                          env={"HOME": str(path.parent), "PACH_CONFIG": str(path.parent / "config")},
                                          timeout=10))
            self.assertFalse((path.parent / "config").exists())
            return self.run.return_value

        self.run.side_effect = probe
        output = StringIO()
        with patch.object(cli, "_pin", return_value=DIGEST), patch.object(
                sys, "argv", ["fork_cli", str(self.a), str(self.b)]), redirect_stdout(output):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), dict(REPORT, sha256=DIGEST))
        self.run.assert_called_once()
        self.assertFalse(self.run.call_args.kwargs["cwd"].exists())

    def test_invalid_pairs_never_inspected_or_run(self):
        root = self.a.parent
        (root / "link").symlink_to(self.b)
        (root / "alias").hardlink_to(self.a)
        (root / "empty").touch()
        os.mkfifo(root / "pipe")
        self.b.write_bytes(b"x" * len(DATA))
        with patch.object(cli, "_pin", return_value=DIGEST):
            for path in [self.a, self.b, root, root / "link", root / "alias", root / "empty",
                         root / "pipe", root / "missing"]:
                with self.subTest(path=path.name), self.assertRaises((OSError, ValueError)):
                    cli.qualify(self.a, path)
        self.meta.assert_not_called()
        self.run.assert_not_called()

    def test_build_metadata_and_input_changes_fail_before_execution(self):
        invalid = [METADATA.replace("go1.24.2", "go1.24.1"), METADATA.replace("pachctl", "pachd"),
                   METADATA + "\tpath\tother\n", METADATA + "\tbuild\tGOOS=darwin\n",
                   METADATA + "\tbuild\tmissing_equals\n"]
        for setting in METADATA.splitlines(keepends=True)[2:]:
            invalid += [METADATA.replace(setting, ""), METADATA.replace(setting, setting.rstrip() + "x\n")]
        with patch.object(cli, "_pin", return_value=DIGEST):
            for case, metadata in enumerate(invalid):
                self.meta.return_value = metadata
                with self.subTest(case=case), self.assertRaises(ValueError):
                    cli.qualify(self.a, self.b)

            def replace(stream):
                self.b.replace(self.a)
                return METADATA

            self.meta.side_effect = replace
            with self.assertRaises(ValueError):
                cli.qualify(self.a, self.b)
        self.run.assert_not_called()

    def test_changed_staged_copy_never_runs(self):
        def replace(stream):
            Path(stream.name).write_bytes(b"changed")
            return METADATA

        self.meta.side_effect = replace
        with patch.object(cli, "_pin", return_value=DIGEST), self.assertRaises(ValueError):
            cli.qualify(self.a, self.b)
        self.run.assert_not_called()

    def test_reject_malformed_or_extra_output_and_version_drift(self):
        raw = json.dumps(VERSION).encode()
        bad = [(raw, b"warning", 0), (raw, b"", 1)]
        for content in (b"", b"\xff", raw + raw, b"notice" + raw, raw + b" " * 4096,
                        b'{"major":2,' + raw[1:], b"[]"):
            bad.append((content, b"", 0))
        for delta in ({"micro": 2.0}, {"internal": "unexpected"}, *({key: "wrong"} for key in VERSION)):
            bad.append((json.dumps(dict(VERSION, **delta)).encode(), b"", 0))
        with patch.object(cli, "_pin", return_value=DIGEST):
            for case, (out, err, code) in enumerate(bad):
                self.run.return_value = subprocess.CompletedProcess([], code, out, err)
                with self.subTest(case=case), self.assertRaises(ValueError):
                    cli.qualify(self.a, self.b)
                self.assertFalse(self.run.call_args.kwargs["cwd"].exists())

    def test_timeout_returns_only_fixed_failure(self):
        self.run.side_effect = subprocess.TimeoutExpired("private-command", 10, output=b"private output")
        output = StringIO()
        with patch.object(cli, "_pin", return_value=DIGEST), patch.object(
                sys, "argv", ["fork_cli", str(self.a), str(self.b)]), redirect_stdout(output):
            self.assertEqual(cli.main(), 1)
        self.assertEqual(json.loads(output.getvalue()), dict(status="blocked", reason="cli_comparison_failed"))
        self.assertFalse(self.run.call_args.kwargs["cwd"].exists())


if __name__ == "__main__":
    unittest.main()
