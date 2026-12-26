"""Prepare the pinned Apple silicon chat server and an existing Llama 3.1 8B GGUF."""
import argparse
from hashlib import sha256, file_digest
from io import BytesIO
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import tarfile
from tempfile import TemporaryDirectory

MODEL_SHA = "667b0c1932bc6ffc593ed1d03f895bf2dc8dc6df21db3042284a6f4416b06a29"
MODEL_SIZE = 4920738944
ARCHIVE_SHA = "41af26b56ca9db03d9576e5f77adb13d20e6ab70be7d6634591b8f088d05fdb6"
URL = ("https://github.com/ggml-org/llama.cpp/releases/download/b13723/"
       "llama-b13723-bin-macos-arm64.tar.gz")


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SystemExit("Use owner-only directories for the runtime and its models.")


def install_server(directory, archive):
    if archive is None:
        raw = subprocess.check_output(["/usr/bin/curl", "-q", "-fsSL", "--max-time", "240",
                                       "--proto", "=https", "--proto-redir", "=https",
                                       "--max-filesize", str(32 << 20), URL])
    else:
        with archive.open("rb") as stream:
            raw = stream.read(32 << 20)
    if sha256(raw).hexdigest() != ARCHIVE_SHA:
        raise SystemExit("The llama.cpp release checksum does not match b13723.")

    directory.mkdir(mode=0o700)
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as release:
        for item in release:
            name = Path(item.name).name
            if name not in ("llama-server", "LICENSE") and not name.endswith(".dylib"):
                continue
            if item.name != "llama-b13723/" + name:
                raise SystemExit("Unexpected llama.cpp archive path.")
            target = directory / name
            if item.isreg():
                with release.extractfile(item) as source, target.open("xb") as dest:
                    shutil.copyfileobj(source, dest)
                target.chmod(0o600 if name == "LICENSE" else 0o700)
            elif (item.issym() and name.endswith(".dylib") and item.linkname.endswith(".dylib")
                  and Path(item.linkname).name == item.linkname):
                target.symlink_to(item.linkname)
            else:
                raise SystemExit("Unexpected llama.cpp archive entry.")
    if not (directory / "llama-server").is_file() or not all(p.is_file() for p in directory.iterdir()):
        raise SystemExit("Incomplete llama.cpp installation.")


def install(runtime, model, archive):
    private_directory(runtime)
    models = runtime / "models"
    private_directory(models)
    target = models / "llama-3.1-8b"
    if os.path.lexists(target):
        raise SystemExit("Chat model directory already exists. Refusing to overwrite.")
    if not model.is_file() or model.stat().st_size != MODEL_SIZE:
        raise SystemExit("Supply the pinned Llama 3.1 8B Q4_K_M GGUF with --model-file.")
    with TemporaryDirectory(dir=models) as temporary:
        stage = Path(temporary) / "stage"
        stage.mkdir(mode=0o700)
        install_server(stage / "bin", archive)
        weights = stage / "model.gguf"
        shutil.copyfile(model, weights)
        weights.chmod(0o600)
        with weights.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != MODEL_SHA:
                raise SystemExit("The Llama 3.1 8B Q4_K_M checksum does not match.")
        if os.path.lexists(target):
            raise SystemExit("Chat model directory appeared during preparation.")
        stage.rename(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True, help="private Agent Manager runtime")
    parser.add_argument("--archive", type=Path, help="local b13723 macOS arm64 tar.gz for offline setup")
    parser.add_argument("--model-file", type=Path, help="existing GGUF (default: Ollama's llama3.1:8b blob)")
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("This server requires Apple silicon.")
    os.umask(0o077)
    model = args.model_file or Path.home() / ".ollama/models/blobs" / ("sha256-" + MODEL_SHA)
    try:
        install(args.runtime.expanduser().absolute(), model, args.archive)
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise SystemExit(f"Chat model setup failed ({type(exc).__name__}). Check files, download and disk space.") from None
    print("Verified and installed llama.cpp b13723 and Llama 3.1 8B Q4_K_M.")


if __name__ == "__main__":
    main()
