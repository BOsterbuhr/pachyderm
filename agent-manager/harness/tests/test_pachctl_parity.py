"""Synthetic Cobra help and process fixtures for the offline MCP parity check."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
from io import StringIO
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "check-pachctl-mcp.py"
SPEC = importlib.util.spec_from_file_location("check_pachctl_mcp", SCRIPT)
parity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parity)

HELP = """Return jobs from a pipeline.

Usage:
  /tmp/test bin/pachctl list job [<job-id>] [flags]

Examples:
      --obsolete string   Not a real flag.

Flags:
  -A, --all-projects        Return jobs from all projects.
      --history string      Include historical versions.
  -i, --input strings       Include only the specified input commits.
      --no-pager            Print to standard output.
      --state stringArray   Match a state. May be repeated.

Global Flags:
      --no-color               Turn off colors.
      --rpc-timeout duration   RPC deadline.
"""
JOB = SimpleNamespace(path=("list", "job"), body="", fixed=("--no-pager",),
                      flags={"all-projects": "boolean", "history": "string", "input": "array", "state": "array"})


class ParityTests(unittest.TestCase):
    def test_parent_help_and_flag_drift(self):
        self.assertEqual(list(parity.differences(JOB, HELP)), [])
        self.assertTrue(list(parity.differences(JOB, "Usage:\n  pachctl list [command]")))
        self.assertTrue(list(parity.differences(JOB, HELP.replace("list job ", "list jobs "))))
        changed = HELP.replace("--history", "--other").replace("stringArray", "uint32").replace("--no-pager", "--pager")
        self.assertEqual(list(parity.differences(JOB, changed)), [
            "missing --history", "--state expects integer in pachctl and array in MCP", "missing fixed --no-pager"])
        self.assertNotIn("obsolete", dict(parity.flags(HELP)))

    def test_custom_repeated_and_fixed_input_flags(self):
        text = """Usage:
  pachctl create branch <repo>@<branch> [flags]

Flags:
  -p, --provenance []string   Branch provenance.
      --trigger-commits int   Commit count.
      --no-color              Turn off colors.
"""
        branch = SimpleNamespace(path=("create", "branch"), body="", fixed=(),
                                 flags={"provenance": "array", "trigger-commits": "integer"})
        self.assertEqual(list(parity.differences(branch, text)), [])
        put = SimpleNamespace(path=("put", "file"), body="data", flags={}, fixed=("--file=-", "--progress=false"))
        text = text.replace("create branch", "put file").replace("--provenance []string", "--file strings")
        text = text.replace("--trigger-commits int", "--progress")
        self.assertEqual(list(parity.differences(put, text)), [])
        self.assertTrue(list(parity.differences(put, text.replace("--file strings", "--file"))))

    def test_list_datum_also_checks_the_optional_stdin_path(self):
        datum = SimpleNamespace(path=("list", "datum"), body="job_or_spec", flags={}, fixed=())
        text = HELP.replace("list job", "list datum")
        self.assertEqual(list(parity.differences(datum, text)), ["missing fixed --file"])
        self.assertEqual(list(parity.differences(datum, text.replace("--history", "--file"))), [])

    def test_only_offline_calls_in_isolated_environment(self):
        version = SimpleNamespace(stdout="2.12.2\n")
        help_reply = SimpleNamespace(stdout=HELP)
        failure = subprocess.CalledProcessError(1, "pachctl", stderr="private diagnostic")
        with patch.object(parity.subprocess, "run", side_effect=[version, help_reply, version, failure]) as run, \
                redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            for expected in (0, 1):
                self.assertEqual(parity.check("/bin/pachctl", {"pachctl_list_job": JOB}), expected)
        self.assertIn("2.12.2", output.getvalue())
        self.assertIn("pachctl_list_job", errors.getvalue())
        self.assertNotIn("private diagnostic", errors.getvalue())
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [["/bin/pachctl", "version", "--client-only"], ["/bin/pachctl", "list", "job", "--help"]] * 2)
        for call in run.call_args_list:
            home = call.kwargs["cwd"]
            self.assertFalse(Path(home).exists())
            self.assertEqual(call.kwargs["env"], dict(HOME=home, PACH_CONFIG=str(Path(home) / "config")))
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
