"""Exercise the operator fences and evidence offline, without any live endpoint."""
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "ops/restore-reader"), *sys.path]):
    import capture
    import rehearse


def deployment(resource="30", generation=7, replicas=1):
    return dict(metadata=dict(uid="original", resourceVersion=resource, generation=generation),
                spec=dict(replicas=replicas))


class LogicalRestoreTests(unittest.TestCase):
    def test_failed_scale_does_not_resume_anyone_elses_pause(self):
        kube, pod = Mock(side_effect=TimeoutError), Mock()
        with self.assertRaises(TimeoutError), contextlib.redirect_stderr(io.StringIO()):
            with capture.quiesce(kube, pod, deployment()):
                self.fail()
        self.assertEqual(kube.call_count, 1)
        pod.assert_not_called()

    def test_resume_only_one_owned_generation(self):
        paused = deployment("41", 8, 0)
        for mutated in (deployment("42", 9, 0), deployment("43", 8, 1), deepcopy(paused)):
            if mutated == paused:
                mutated["metadata"]["uid"] = "different"
            kube = Mock()
            with self.assertRaisesRegex(RuntimeError, "deployment_changed"):
                with capture.quiesce(kube, Mock(return_value=mutated), deployment()):
                    pass
            self.assertEqual(kube.call_count, 2)
        kube = Mock()
        with self.assertRaises(InterruptedError), contextlib.redirect_stdout(io.StringIO()):
            with capture.quiesce(kube, Mock(return_value=paused), deployment()):
                raise InterruptedError
        self.assertIn("--resource-version=30", kube.call_args_list[0].args)
        self.assertIn("--current-replicas=0", kube.call_args_list[2].args)
        self.assertIn("--resource-version=41", kube.call_args_list[2].args)

    def test_reject_unpaired_objects_duplicate_paths_and_escape(self):
        key = "chunk/" + "c"*64 + "." + "d"*16

        def sample(paths):
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                for path in paths:
                    item = tarfile.TarInfo(path)
                    item.size = 1
                    archive.addfile(item, io.BytesIO(b"x"))
            return capture.members(raw.getvalue())

        pair = [key, key+".attrs"]
        self.assertEqual(len(sample(pair)), 2)
        for paths in ([key], [key+".attrs"], pair+[key], pair+["../escape"], ["chunk/not_a_chunk"]):
            with self.assertRaises(RuntimeError):
                sample(paths)

    def test_mixed_capture_rejected_before_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            inv = json.dumps(dict(database_sha256="wrong", objects_sha256="wrong")).encode()
            for name, data in [("inventory.json", inv), ("metadata.dump", b"db"), ("objects.tar", b"x")]:
                (d / name).touch(mode=0o600)
                (d / name).write_bytes(data)
            with patch.object(rehearse, "docker") as docker:
                with self.assertRaisesRegex(RuntimeError, "mixed_backup"):
                    rehearse.inventory(d, capture.sha(inv))
                with self.assertRaisesRegex(RuntimeError, "wrong_inventory"):
                    rehearse.inventory(d, "wrong")
                docker.assert_not_called()

    def test_interrupt_can_remove_only_exact_container(self):
        for same in (False, True):
            ids = [["a"*64 if same else "b"*64], []]
            removed = []

            def docker(op, *args, **kwargs):
                if op == "run":
                    Path(args[args.index("--cidfile")+1]).write_text("a"*64)
                    self.assertIn("--network=none", args)
                    self.assertIn("--read-only", args)
                    self.assertIn("--cap-drop=ALL", args)
                    raise TimeoutError
                if op == "ps":
                    return "\n".join(ids.pop(0)).encode()
                if op == "rm":
                    removed.append(args[-1])

            with patch.object(rehearse, "docker", docker):
                with self.assertRaises(TimeoutError if same else RuntimeError):
                    rehearse.isolated(b"...", "test")
            self.assertEqual(removed, ["a"*64] if same else [])

    def test_only_explicit_object_not_found_qualifies(self):
        good = b"verified 3 reports, 3 inputs, 3 outputs\n"
        for error in [b"timeout", b"file verification failed", b"missing chunk"]:
            failure = subprocess.CalledProcessError(1, "docker", stderr=error)
            with patch.object(rehearse, "inventory", return_value=(b"db", {})), \
                    patch.object(rehearse, "private", return_value=b"reader"), \
                    patch.object(rehearse, "trial", side_effect=[good, failure]):
                if error == b"missing chunk":
                    self.assertTrue(rehearse.rehearse(None, "", None)["missing_chunks_rejected"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "unverified_negative"):
                        rehearse.rehearse(None, "", None)

    def test_real_sample_includes_both_sides_of_all_three_jobs(self):
        data = json.loads((ROOT / "evidence/logical-restore.json").read_bytes())
        self.assertEqual(data["original_commits"], rehearse.pins())
        self.assertEqual((data["network"], data["reader"]), ("none", "read-only"))
        self.assertEqual(data["status"], "verified")
        self.assertTrue(data["missing_chunks_rejected"])
        self.assertFalse(data["sessions_restored"] or data["staging_authorized"])
        self.assertGreater(data["chunk_files"], 0)
