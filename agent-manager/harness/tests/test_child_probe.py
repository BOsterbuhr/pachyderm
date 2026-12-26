from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pach_harness import child_probe as probe
from pach_harness.live_pach import PachError, _sha


class ReportClient:
    project = "pam-tree-0123456789"

    def __init__(self):
        self.files = {}
        self.attempts = 0
        self.lose_finish = False

    def _write(self, repo, path, body):
        self.attempts += 1
        commit = f"{self.attempts:012d}4" + "1" * 19
        self.before_upload(self.project, None, repo, commit, len(body), _sha(body))
        self.files[repo, commit, path] = body
        if self.lose_finish:
            raise PachError("private")
        return commit

    def _read(self, repo, commit, path, binding):
        body = self.files[repo, commit, path]
        if binding != (len(body), _sha(body)):
            raise PachError("corrupt readback")
        return {}, body


class ChildProbeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.client = ReportClient()
        self.robots = {actor: probe.RobotCredentials(project=self.client.project,
                       deployment_id="d"*32, session_token=str(index)*32,
                       principal="robot:pam-check-" + str(index)*24)
                       for index, actor in enumerate(("a1", "a4", "a6"), 1)}
        self.options = dict(tenant="synthetic", project=self.client.project, run_id="b"*32,
                            budget=probe._LIMIT,
                            actors={a: (r.principal, None if a == "a1" else "a1")
                                    for a, r in self.robots.items()})
        self.enterContext(patch.object(probe, "_client", return_value=self.client))

    def test_reopen_charge_and_resolve(self):
        rows = probe._publish_reports(self.folder, self.options, None, self.robots)
        self.assertEqual(self.client.attempts, 2)
        self.assertEqual(sum(r["size"] for r in rows.values()), probe._LIMIT)
        for actor, row in rows.items():
            args = self.folder, self.options, None, self.robots["a1"], row["handle_id"]
            self.assertEqual(probe.resolve(*args)[1], probe._REPORTS[actor])
            self.client.files[row["repo"], row["commit"], row["path"]] = b"changed"
            with self.assertRaises(PachError):
                probe.resolve(*args)

    def test_recover_admission_from_private_bytes_and_independent_pin(self):
        folder = self.folder / self.client.project
        folder.mkdir(mode=0o700)
        record = probe._manifest(self.options)
        pin = _sha(probe._encode(record))
        probe.coexist._save(folder, "admission.json", record)
        rows = probe._publish_reports(folder, self.options, None, self.robots)
        restored = probe._restore(folder, pin, self.robots["a1"])
        self.assertEqual(restored, self.options)
        self.assertEqual(probe.resolve(folder, restored, None, self.robots["a1"],
                                       rows["a4"]["handle_id"])[1], probe._REPORTS["a4"])
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, "0"*64, self.robots["a1"])
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, pin, self.robots["a6"])
        record["actors"]["a4"].append("extra")
        (folder / "admission.json").write_bytes(probe._encode(record))
        with self.assertRaises(probe.auth.Blocked):
            probe._restore(folder, _sha(probe._encode(record)), self.robots["a1"])

    def test_uncertain_write_never_reopens_as_new(self):
        self.client.lose_finish = True
        with self.assertRaises(PachError):
            probe._publish_reports(self.folder, self.options, None, self.robots)
        ledger = probe.ChildHandles(self.folder / "handles.db", **self.options)
        self.assertEqual(ledger.usage(), len(probe._REPORTS["a4"]))
        with self.assertRaisesRegex(probe.auth.Blocked, "unverified_reservation"):
            probe._publish(self.client, ledger, probe._identity(self.robots["a4"], "a4"), "a4",
                           probe._REPORTS["a4"], self.folder)
        self.assertEqual(self.client.attempts, 1)

    def test_denial_requires_both_interfaces_and_a_current_session(self):
        row = dict(repo="evidence-a4", path="/report.md", commit="b"*12+"4"+"a"*19, sha256="a"*64)
        with patch.object(probe.RobotCredentials, "_verify") as verify, \
                patch.object(probe.native_access, "_pfs", return_value="forbidden"), \
                patch.object(probe.native_access, "_s3", return_value="unavailable") as s3:
            with self.assertRaises(probe.auth.Blocked):
                probe._probe(None, self.robots["a6"], row, permitted=False)
            s3.return_value = "forbidden"
            probe._probe(None, self.robots["a6"], row, permitted=False)
            verify.side_effect = PachError("wrong principal")
            with self.assertRaises(PachError):
                probe._probe(None, self.robots["a6"], row, permitted=False)

    def test_never_adopt_existing_project_or_print_native_errors(self):
        args = ["--native", "--runtime", str(self.folder), "--project", self.client.project]
        (self.folder / self.client.project).mkdir()
        with patch.object(probe.native_pilot, "_admin") as admin, redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(args), 1)
            admin.assert_not_called()
            self.assertEqual(json.loads(out.getvalue())["reason"], "fresh_project_required")
        with patch.object(probe, "run", side_effect=PachError("secret")), redirect_stdout(StringIO()) as out:
            self.assertEqual(probe.main(args), 1)
            self.assertNotIn("secret", out.getvalue())
