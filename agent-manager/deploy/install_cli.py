"""Install only the checksum-verified Linux CLI into the build stage."""
import hashlib
from pathlib import Path
import platform
import shutil
import tarfile
import tempfile
from urllib.request import urlopen

RELEASE = "2.12.2"
ARCHIVES = {
    "x86_64": ("amd64", "843a4e18288225e94f72531a7037dc00c178a2288a29798fefe9b8f03e686e22"),
    "aarch64": ("arm64", "6c65703940d05be35561b9e007cfe8a01e26208f7d2a6c158695eb5a4a8e8615"),
}


def install():
    arch, digest = ARCHIVES[platform.machine()]
    name = f"pachctl_{RELEASE}_linux_{arch}"
    url = f"https://github.com/pachyderm/pachyderm/releases/download/v{RELEASE}/{name}.tar.gz"
    path = Path("/usr/local/bin/pachctl")
    with tempfile.TemporaryFile() as archive:
        with urlopen(url, timeout=120) as response:
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        if hashlib.file_digest(archive, "sha256").hexdigest() != digest:
            raise SystemExit("pachctl release checksum mismatch")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as package:
            item = package.getmember(name + "/pachctl")
            if not item.isfile():
                raise SystemExit("Unexpected CLI archive")
            with package.extractfile(item) as stream, path.open("xb") as output:
                shutil.copyfileobj(stream, output)
        path.chmod(0o755)


if __name__ == "__main__":
    install()
