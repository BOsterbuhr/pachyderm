"""Small synthetic release and GGUF fixtures. Never contact GitHub or use real weights."""
from hashlib import sha256
import importlib.util
from io import BytesIO
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "prepare-chat-model.py"
SPEC = importlib.util.spec_from_file_location("prepare_chat_model", SCRIPT)
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


def release(link):
    data = BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name in ("llama-server", "libggml.1.dylib", "LICENSE", "llama-cli"):
            item = tarfile.TarInfo("llama-b13723/" + name)
            item.size = len(name)
            archive.addfile(item, BytesIO(name.encode()))
        item = tarfile.TarInfo("llama-b13723/libggml.dylib")
        item.type = tarfile.SYMTYPE
        item.linkname = link
        archive.addfile(item)
    return data.getvalue()


class PrepareChatModelTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.home / "runtime"
        self.installed = self.runtime / "models" / "llama-3.1-8b"
        self.source = self.home / "source"
        self.source.write_bytes(b"GGUF")
        self.archive = self.home / "archive"
        self.archive.write_bytes(release("libggml.1.dylib"))
        self.fetch = self.enterContext(patch.object(setup.subprocess, "check_output"))
        self.enterContext(patch.multiple(setup, MODEL_SHA=sha256(b"GGUF").hexdigest(),
                                         MODEL_SIZE=4, ARCHIVE_SHA=sha256(self.archive.read_bytes()).hexdigest()))

    def test_private_install_preserves_libraries_and_source(self):
        setup.install(self.runtime, self.source, self.archive)
        self.fetch.assert_not_called()
        binary = self.installed / "bin"
        self.assertEqual((binary / "llama-server").stat().st_mode & 0o777, 0o700)
        self.assertEqual((binary / "libggml.dylib").read_bytes(), b"libggml.1.dylib")
        self.assertFalse((binary / "llama-cli").exists())
        model = self.installed / "model.gguf"
        self.assertEqual(model.stat().st_mode & 0o777, 0o600)
        self.assertFalse(model.samefile(self.source))
        with self.assertRaisesRegex(SystemExit, "already exists"):
            setup.install(self.runtime, self.source, None)
        self.fetch.assert_not_called()
        self.assertEqual(model.read_bytes(), b"GGUF")

    def test_reject_wrong_model_or_download_without_publishing(self):
        self.fetch.return_value = b"wrong"
        with self.assertRaisesRegex(SystemExit, "release checksum"):
            setup.install(self.runtime, self.source, None)
        self.assertIn("--proto-redir", self.fetch.call_args.args[0])
        self.source.write_bytes(b"oops")
        with self.assertRaisesRegex(SystemExit, "Q4_K_M checksum"):
            setup.install(self.runtime, self.source, self.archive)
        self.assertEqual(list(self.installed.parent.iterdir()), [])

    def test_reject_escaping_library_link(self):
        raw = release("../outside.dylib")
        self.archive.write_bytes(raw)
        with patch.object(setup, "ARCHIVE_SHA", sha256(raw).hexdigest()), \
                self.assertRaisesRegex(SystemExit, "archive entry"):
            setup.install(self.runtime, self.source, self.archive)
        self.assertFalse(self.installed.exists())

    def test_reject_redirected_or_shared_models_directory(self):
        self.runtime.mkdir(mode=0o700)
        models = self.runtime / "models"
        models.symlink_to(self.home)
        with self.assertRaisesRegex(SystemExit, "owner-only"):
            setup.install(self.runtime, self.source, None)
        models.unlink()
        models.mkdir()
        models.chmod(0o755)
        with self.assertRaisesRegex(SystemExit, "owner-only"):
            setup.install(self.runtime, self.source, None)
        self.fetch.assert_not_called()
