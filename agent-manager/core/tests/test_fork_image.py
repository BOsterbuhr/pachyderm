"""Offline checks for pinned OCI packaging and the isolated version probe."""
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch


OPS = Path(__file__).resolve().parents[2] / "ops"
spec = importlib.util.spec_from_file_location("fork_image", OPS / "fork_image.py")
image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image)
BINARY = b"synthetic pachd"
BINARY_SHA = hashlib.sha256(BINARY).hexdigest()
LAYER_SHA = "bb26c25fd917e9c70656155fe13e665e0b7314eaaafa84132f38dc72d82c71e7"


class PackagingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "synthetic"
        self.file.write_bytes(BINARY)
        self.enterContext(patch.object(image.binary, "EXPECTED_SHA256", BINARY_SHA))

    def test_release_index_to_config(self):
        self.assertEqual(image.release_config(),
                         "sha256:472d7cb8e1938a43cdaca2eb35d30934075fbbb1e7ce8d433789c9bffd8d0359")
        folder = "pachd-2.12.2"
        shutil.copytree(OPS / folder, self.root / folder)
        lock = self.root / "stack.lock.json"
        shutil.copyfile(OPS / lock.name, lock)
        for path, error in [(self.root / folder / "index.json", "wrong_index"),
                            (self.root / folder / "linux-arm64.json", "wrong_platform_manifest"),
                            (lock, "release_pin_changed")]:
            with self.subTest(target=path.name):
                original = path.read_bytes()
                path.write_bytes(original.replace(image.INDEX.encode(), b"other") if path == lock
                                 else original + b" ")
                with self.assertRaisesRegex(ValueError, error):
                    image.release_config(self.root)
                path.write_bytes(original)
        with patch.object(image, "BASE_CONFIG", "different"), self.assertRaisesRegex(
                ValueError, "wrong_registry_config"):
            image.release_config(self.root)

    def test_deterministic_layer_and_archive(self):
        layer = image.server_layer(self.file)
        self.assertEqual(hashlib.sha256(layer).hexdigest(), LAYER_SHA)
        with tarfile.open(fileobj=BytesIO(layer)) as tar:
            member, = tar.getmembers()
            self.assertEqual((member.name, member.mode, member.mtime), ("pachd", 0o755, 0))
            self.assertEqual(tar.extractfile(member).read(), BINARY)
        first, second, smoke = (self.root / name for name in ("a", "b", "test"))
        one = image.package(first, image.TAG, [], layer)
        self.assertEqual(one, image.package(second, image.TAG, [], image.server_layer(self.file)))
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(one, image.package(smoke, "local:smoke", [], layer))
        self.assertNotEqual(first.read_bytes(), smoke.read_bytes())
        with tarfile.open(first) as tar:
            config = json.load(tar.extractfile(image.blob_name(one["config"])))
            self.assertEqual(config["rootfs"]["diff_ids"], ["sha256:" + LAYER_SHA])
            self.assertIn("PFS_RESTRICT_METADATA=true", config["config"]["Env"])

    def test_recheck_at_packaging(self):
        link = self.root / "alias"
        link.symlink_to(self.file)
        with self.assertRaises(OSError):
            image.server_layer(link)
        self.file.write_bytes(BINARY + b"!")
        with self.assertRaisesRegex(ValueError, "changed_executable"):
            image.server_layer(self.file)

    def test_publish_verified_file_only_once(self):
        dest = self.root / "image.tar"
        with self.assertRaisesRegex(ValueError, "copy_failed"):
            image.publish(self.file, dest, "wrong")
        with patch.object(image.shutil, "copyfileobj", side_effect=OSError), self.assertRaises(OSError):
            image.publish(self.file, dest, BINARY_SHA)
        self.assertEqual(set(self.root.iterdir()), {self.file})
        image.publish(self.file, dest, BINARY_SHA)
        self.file.write_bytes(b"different")
        with self.assertRaises(FileExistsError):
            image.publish(self.file, dest, hashlib.sha256(b"different").hexdigest())
        self.assertEqual(dest.read_bytes(), BINARY)
        self.assertEqual(set(self.root.iterdir()), {self.file, dest})


class SmokeTests(unittest.TestCase):
    tag = "pam-local/pachd-check:synthetic"
    config = "sha256:" + "a" * 64
    cid = "b" * 64

    def setUp(self):
        self.loaded = self.ran = self.removed = False
        self.settings = dict(Entrypoint=["/pachd"], User="1000", Env=[image.FLAG],
                             Labels={"org.opencontainers.image.revision": image.binary.REVISION})
        self.info = dict(Id=self.config, Architecture="arm64", Os="linux", Config=self.settings)
        self.runner = {}
        self.result = b"arm64\nlinux\n2.12.2-pam.23ebd2e584d4\n"
        self.run = self.enterContext(patch.object(image.subprocess, "run", side_effect=self.fake))

    def fake(self, command, *, check, capture_output, timeout):
        self.assertLessEqual(self.run.call_count, 15)
        self.assertTrue(check and capture_output and 0 < timeout <= 90)
        self.assertEqual(command[:3], ["docker", "--context", "desktop-linux"])
        args, out = command[3:], b""
        if args == ["image", "ls", "-q", self.tag]:
            out = self.config.encode() if self.loaded else b""
        elif args == ["image", "load", "--input", "synthetic.tar"]:
            self.assertFalse(self.loaded)
            self.loaded = True
        elif args == ["image", "inspect", self.tag]:
            out = json.dumps([self.info]).encode()
        elif args[0] == "run":
            self.assertEqual(args[-3:], [self.config, "--mode", "version"])
            self.assertTrue({"--network=none", "--pull=never", "--read-only", "--cap-drop=ALL"} <= set(args))
            self.ran = True
            self.name = args[args.index("--name") + 1]
            self.label = "pam.image-smoke=" + self.name
            self.assertEqual(args[args.index("--label") + 1], self.label)
            if self.result is None:
                raise subprocess.TimeoutExpired(command, timeout)
            out = self.result
        elif args[0] == "ps":
            self.assertEqual(args, ["ps", "-aq", "--no-trunc", "--filter", "label=" + self.label])
            out = b"" if self.removed else self.cid.encode()
        elif args == ["container", "inspect", self.cid]:
            runner = dict(Name="/" + self.name, Id=self.cid, Image=self.config,
                          Config={"Labels": {"pam.image-smoke": self.name}})
            runner.update(self.runner)
            out = json.dumps([runner]).encode()
        elif args == ["container", "rm", "--force", self.cid]:
            self.removed = True
        elif args == ["image", "rm", self.tag]:
            self.loaded = False
        else:
            self.fail("unexpected container operation")
        return subprocess.CompletedProcess(command, 0, out)

    def smoke(self):
        image.smoke(Path("synthetic.tar"), self.tag, self.config)

    def test_isolated_smoke(self):
        self.smoke()
        self.assertTrue(self.ran and self.removed)
        self.assertFalse(self.loaded)

    def test_wrong_version(self):
        self.result = b"arm64\nlinux\n2.12.2\n"
        with self.assertRaisesRegex(ValueError, "unexpected_version"):
            self.smoke()
        self.assertTrue(self.removed)
        self.assertFalse(self.loaded)

    def test_timeout_still_cleans_up(self):
        self.result = None
        with self.assertRaises(subprocess.TimeoutExpired):
            self.smoke()
        self.assertTrue(self.removed)
        self.assertFalse(self.loaded)

    def test_conflicting_flags_block_run(self):
        self.settings["Env"].append("PFS_RESTRICT_METADATA=false")
        with self.assertRaisesRegex(ValueError, "unexpected_loaded_image"):
            self.smoke()
        self.assertFalse(self.ran or self.loaded)

    def test_foreign_image_untouched(self):
        self.info["Id"] = "sha256:" + "c" * 64
        with self.assertRaisesRegex(ValueError, "image_changed"):
            self.smoke()
        self.assertFalse(self.ran)
        self.assertTrue(self.loaded)

    def test_foreign_runner_untouched(self):
        for change in (dict(Id="foreign"), dict(Name="/foreign"), dict(Image="foreign"),
                       dict(Config={"Labels": {}})):
            with self.subTest(changed=list(change)):
                self.run.reset_mock()
                self.runner = change
                with self.assertRaisesRegex(ValueError, "runner_changed"):
                    self.smoke()
                self.assertFalse(self.removed or self.loaded)

    def test_preexisting_tag_untouched(self):
        self.loaded = True
        with self.assertRaisesRegex(ValueError, "tag_already_present"):
            self.smoke()
        self.assertEqual(self.run.call_count, 1)
        self.assertTrue(self.loaded)


if __name__ == "__main__":
    unittest.main()
