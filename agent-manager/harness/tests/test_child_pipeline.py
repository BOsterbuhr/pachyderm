"""Compose the independent handle and job checks with the synthetic native protocol."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import child_pipeline as probe, child_probe
from pach_harness.live_pach import _encode, _sha

if __package__:
    from . import test_handle_job as fixture
else:
    import test_handle_job as fixture


class PipelineProbeTests(unittest.TestCase):
    def test_recover_and_reject_substitutions_without_duplicate_job(self):
        self.exercise(False)

    def test_file_reader_is_pinned_and_rechecked_during_recovery(self):
        self.exercise(True)

    def exercise(self, required):
        cluster = fixture.fake.Cluster()
        self.enterContext(patch.object(fixture.fake, "PROJECT", fixture.PROJECT))
        self.enterContext(patch.object(fixture.fake, "PIPELINE", fixture.PIPELINE))
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / fixture.PROJECT
        root.mkdir(mode=0o700)
        writer = fixture.writer(cluster)
        cluster.spec = writer._spec
        writer._spec_id = writer._revision()
        parent = fixture.replace(fixture.WRITER, principal="robot:pam-parent")
        options = dict(tenant="synthetic", project=fixture.PROJECT, budget=child_probe._LIMIT,
                       run_id="1"*32, actors={"a1": (parent.principal, None), "a4": ("robot:pam-a", "a1"),
                                              "a6": ("robot:pam-b", "a1")})
        manifest = child_probe._manifest(options, file_reader=required)
        probe.coexist._save(root, "admission.json", manifest)
        reports = {a: dict(fixture.ROW, run_id=options["run_id"], owner=a, handle_id=a[1]*32,
                           repo="evidence-" + a, commit=a[1]*32, sha256=_sha(body), size=len(body))
                   for a, body in child_probe._REPORTS.items()}

        def resolve(folder, restored, cli, manager, handle, *, file_reader, pipeline):
            self.assertTrue(pipeline)
            self.assertIs(file_reader, required)
            self.assertEqual(options, restored)
            self.assertEqual(manager, parent)
            row, = (r for r in reports.values() if r["handle_id"] == handle)
            return row, child_probe._REPORTS[row["owner"]]

        def reopen(directory, pin, *args):
            self.assertEqual(pin, _sha(_encode(manifest)))
            self.assertIs(args[-1], required)
            channel = Mock()
            probe._resume(channel, directory, pin, *args[:-1], not required)
            channel.send.assert_called_once_with(None)
            channel.reset_mock()
            probe._resume(channel, directory, pin, *args)
            channel.send.assert_called_once()
            return channel.send.call_args.args[0]

        with patch.object(child_probe, "_client", side_effect=lambda *_: fixture.writer(cluster)), \
                patch.object(child_probe, "resolve", side_effect=resolve), \
                patch.object(child_probe, "_check_publisher") as check, \
                patch.object(probe, "_fresh_manager", side_effect=reopen), \
                patch.object(probe.coexist, "_jobs", return_value={}) as jobs:
            result = probe._exercise(root, options, None, parent, fixture.WRITER, writer, reports,
                                     file_reader=required)
        self.assertEqual(check.call_count, int(required))
        self.assertEqual(cluster.count, 1)
        jobs.assert_called_once_with(writer, writer._spec_id, {result["job"]["job"]})
        self.assertTrue(result["substituted_handle_refused"])
        self.assertTrue(result["simulated_empty_output_refused"])
        self.assertEqual(result["job"]["source_commit"], reports["a4"]["commit"])
        self.assertEqual(len((root / "job.jsonl").read_bytes().splitlines()), 3)

    def test_unexpected_error_cannot_pass_as_missing_output(self):
        with self.assertRaisesRegex(probe.Blocked, "unexpected_job_error"):
            probe._hold(Mock(side_effect=probe.handle_job.HandleJobError("handle_unavailable")),
                        "missing_or_mismatched_result")
        with self.assertRaisesRegex(probe.Blocked, "expected_job_hold_missing"):
            probe._hold(lambda: None, "publication_unknown")
