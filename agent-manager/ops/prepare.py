"""Fetch only the locked Darwin arm64 tools. Never install into the user PATH."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import subprocess
import tarfile
import zipfile


def payload(asset, raw):
    if hashlib.sha256(raw).hexdigest() != asset["sha256"]:
        raise SystemExit(f"Checksum failed for {asset['file']}")
    member = asset["member"]
    if member is None:
        return raw
    if asset["file"].endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            return archive.read(member)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        item = archive.getmember(member)
        if not item.isreg():
            raise SystemExit("Expected a single regular binary")
        return archive.extractfile(item).read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("--cache", type=Path, help="Use only local release archives from this directory")
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise SystemExit("These pins target Apple silicon only")
    os.umask(0o077)
    root = args.runtime.absolute()
    root.mkdir(mode=0o700)  # Fresh only. Do not modify a previous session.
    manifest = json.loads(Path(__file__).with_name("stack.lock.json").read_bytes())
    for asset in manifest["assets"]:
        if args.cache:
            raw = (args.cache / asset["file"]).read_bytes()
        else:
            raw = subprocess.check_output(["curl", "-q", "-fsSL", "--max-time", "240",
                                           "--proto", "=https", "--proto-redir", "=https", asset["url"]])
        data = payload(asset, raw)
        target = root / asset["install"]
        target.parent.mkdir(exist_ok=True, parents=True)
        with target.open("xb") as stream:
            stream.write(data)
        if target.parent.name == "bin":
            target.chmod(0o700)
        print("Verified", asset["file"])


if __name__ == "__main__":
    main()
