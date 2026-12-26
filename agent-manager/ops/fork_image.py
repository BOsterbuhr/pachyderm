"""Build two local ARM64 OCI candidates and smoke-test the pinned version offline."""
import argparse
import hashlib
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import fork_binary as binary
finally:
    sys.path.pop(0)


BASE = "pachyderm/pachd:2.12.2"
OPS = Path(__file__).resolve().parent
INDEX = "sha256:69e264273bf7e17f254c388a5daa406c9aefdf54a692595cf4dc2f4b841312b1"
PLATFORM = "sha256:b2e2b89b9d29d3d922841c84fb2abde96fb4f40e3e430ba2d39400a04e53f970"
# Docker Desktop saves an OCI manifest with uncompressed layers. Its image
# configuration still binds the exact root filesystem from the registry.
BASE_MANIFEST = "sha256:13815e50599be653c702888837f8f74edf8028def2a9e2efe1b828f5bced3c46"
BASE_CONFIG = "sha256:472d7cb8e1938a43cdaca2eb35d30934075fbbb1e7ce8d433789c9bffd8d0359"
VERSION = "2.12.2-pam." + binary.REVISION[:12]
TAG = "pam-local/pachd:" + VERSION
OCI = "application/vnd.oci.image."
FLAG = "PFS_RESTRICT_METADATA=true"
ASSETS = {"LICENSE", "licenses/apache_v2.0.txt", "dex-assets/static/main.css",
          "etc/ssl/certs/ca-certificates.crt", "tmp"}
PG = {"usr/lib/postgresql/17/bin/pg_dump", "usr/lib/postgresql/17/bin/psql"}
DOCKER = ("docker", "--context", "desktop-linux")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(data):
    return "sha256:" + sha256(data).hexdigest()


def blob_name(key):
    return "blobs/sha256/" + key.removeprefix("sha256:")


def add(archive, name, data, mode=0o644):
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    archive.addfile(info, BytesIO(data))


def pinned(archive, key, limit):
    # Read by digest. Never extract host paths or trust a mutable image tag.
    info = archive.getmember(blob_name(key))
    require(info.isfile() and 0 < info.size <= limit, "invalid_blob")
    with archive.extractfile(info) as stream:
        data = stream.read()
    require(digest(data) == key, "unverified_blob")
    return data


def release_config(path=OPS):
    lock = json.loads((path / "stack.lock.json").read_bytes())
    require(lock["observed_images"]["docker.io/" + BASE] == "docker.io/pachyderm/pachd@" + INDEX,
            "release_pin_changed")
    root = path / "pachd-2.12.2"
    index = (root / "index.json").read_bytes()
    require(digest(index) == INDEX, "wrong_index")
    descriptor, = [d for d in json.loads(index)["manifests"]
                   if d["platform"] == {"os": "linux", "architecture": "arm64"}]
    manifest = (root / "linux-arm64.json").read_bytes()
    require(descriptor["size"] == len(manifest) and digest(manifest) == descriptor["digest"] == PLATFORM,
            "wrong_platform_manifest")
    config = json.loads(manifest)["config"]["digest"]
    require(config == BASE_CONFIG, "wrong_registry_config")
    return config


def base_layers(source):
    with tarfile.open(source, mode="r:") as archive:
        manifest = json.loads(pinned(archive, BASE_MANIFEST, 16384))
        require(manifest["config"]["digest"] == release_config(), "unexpected_base")
        config = json.loads(pinned(archive, BASE_CONFIG, 16384))
        require(config["architecture"] == "arm64" and config["os"] == "linux"
                and config["config"]["Entrypoint"] == ["/pachd"] and config["config"]["User"] == "1000",
                "wrong_platform")
        require([d["digest"] for d in manifest["layers"]] == config["rootfs"]["diff_ids"],
                "root_filesystem_changed")
        layers, files = [], set()
        for desc in manifest["layers"]:
            require(desc["mediaType"] == OCI + "layer.v1.tar", "wrong_encoding")
            data = pinned(archive, desc["digest"], 160 << 20)
            with tarfile.open(fileobj=BytesIO(data), mode="r:") as layer:
                members = layer.getmembers()
                names = {m.name for m in members}
                if "pachd" in names:
                    require(len(members) == 1 and members[0].isfile(), "mixed_server_layer")
                    continue
                files.update(m.name for m in members if m.isfile() or m.isdir())
            layers.append(data)
        require(len(layers) + 1 == len(manifest["layers"]) and ASSETS <= files, "missing_base_assets")
        return layers, files


def server_layer(executable):
    fd = os.open(executable, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 256 << 20, "invalid_size")
        data = source.read(info.st_size + 1)
        require(len(data) == info.st_size, "file_changed")
    require(sha256(data).hexdigest() == binary.EXPECTED_SHA256, "changed_executable")
    stream = BytesIO()
    with tarfile.open(fileobj=stream, mode="w:", format=tarfile.USTAR_FORMAT) as layer:
        add(layer, "pachd", data, 0o755)
    return stream.getvalue()


def package(path, tag, layers, server):
    """Use deterministic uncompressed layers, with only the fork at /pachd."""
    with tarfile.open(path, mode="x:", format=tarfile.USTAR_FORMAT) as archive:
        def blob(kind, data):
            key = digest(data)
            add(archive, blob_name(key), data)
            return dict(mediaType=OCI + kind, digest=key, size=len(data))

        descriptors = [blob("layer.v1.tar", data) for data in [*layers, server]]
        config = blob("config.v1+json", dump({
            "architecture": "arm64", "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [d["digest"] for d in descriptors]},
            "config": {
                "Entrypoint": ["/pachd"], "WorkingDir": "/", "User": "1000",
                "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", FLAG],
                "Labels": {"org.opencontainers.image.revision": binary.REVISION,
                           "org.opencontainers.image.version": VERSION,
                           "org.opencontainers.image.base.digest": PLATFORM,
                           "org.opencontainers.image.source": "https://github.com/BOsterbuhr/pachyderm",
                           "pam.scope": "isolated-smoke-only"},
            },
        }))
        manifest = blob("manifest.v1+json", dump(dict(schemaVersion=2, mediaType=OCI + "manifest.v1+json",
                                                       config=config, layers=descriptors)))
        manifest["annotations"] = {"io.containerd.image.name": "docker.io/" + tag,
                                   "org.opencontainers.image.ref.name": tag.split(":")[1]}
        add(archive, "oci-layout", dump({"imageLayoutVersion": "1.0.0"}))
        add(archive, "index.json", dump(dict(schemaVersion=2, mediaType=OCI + "index.v1+json",
                                             manifests=[manifest])))
        add(archive, "manifest.json", dump([dict(Config=blob_name(config["digest"]), RepoTags=[tag],
                                                 Layers=[blob_name(d["digest"]) for d in descriptors])]))
    return dict(manifest=manifest["digest"], config=config["digest"], server_layer=descriptors[-1]["digest"])

def docker(*args):
    return subprocess.run([*DOCKER, *args], check=True, capture_output=True, timeout=90).stdout


def validate_image(info, config):
    settings = info["Config"]
    require(info["Id"] == config and info["Architecture"] == "arm64" and info["Os"] == "linux"
            and settings["Entrypoint"] == ["/pachd"] and settings["User"] == "1000"
            and not settings.get("Cmd") and settings["Labels"]["org.opencontainers.image.revision"] == binary.REVISION
            and [v for v in settings["Env"] if v.startswith("PFS_RESTRICT_METADATA=")] == [FLAG],
            "unexpected_loaded_image")


def remove_runner(name, label, config):
    def matching():
        return docker("ps", "-aq", "--no-trunc", "--filter", "label=" + label).decode().splitlines()

    ids = matching()
    if ids:
        require(len(ids) == 1, "unexpected_runner")
        info, = json.loads(docker("container", "inspect", ids[0]))
        require(info["Name"] == "/" + name and info["Image"] == config and info["Id"] == ids[0]
                and info["Config"]["Labels"].get("pam.image-smoke") == name, "runner_changed")
        docker("container", "rm", "--force", ids[0])
    require(not matching(), "runner_cleanup_unverified")


def smoke(archive, tag, config):
    require(not docker("image", "ls", "-q", tag).strip(), "tag_already_present")
    try:
        docker("image", "load", "--input", str(archive))
        info, = json.loads(docker("image", "inspect", tag))
        validate_image(info, config)
        name = "pam-image-check-" + secrets.token_hex(16)
        label = "pam.image-smoke=" + name
        try:
            output = docker("run", "--name", name, "--label", label, "--pull=never", "--network=none",
                            "--read-only", "--pids-limit=96", "--memory=512m", "--cap-drop=ALL",
                            "--security-opt=no-new-privileges", config, "--mode", "version")
            require(output.splitlines() == [b"arm64", b"linux", VERSION.encode()], "unexpected_version")
        finally:
            remove_runner(name, label, config)
    finally:
        if docker("image", "ls", "-q", tag).strip():
            current, = json.loads(docker("image", "inspect", tag))
            require(current["Id"] == config, "image_changed")
            docker("image", "rm", tag)
        require(not docker("image", "ls", "-q", tag).strip(), "cleanup_unverified")


def archive_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def publish(src, output, checksum):
    # Publish only a fully written, verified archive. Never replace an existing path.
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        candidate = Path(tmp) / "candidate.tar"
        with src.open("rb") as inp, candidate.open("xb") as dst:
            shutil.copyfileobj(inp, dst)
        require(archive_digest(candidate) == checksum, "copy_failed")
        os.link(candidate, output)


def qualify(first, second, output=None):
    build = binary.compare(first, second)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "base.tar"
        docker("image", "save", "--output", str(source), BASE)
        layers, files = base_layers(source)
        a, b = root / "first.tar", root / "second.tar"
        one = package(a, TAG, layers, server_layer(first))
        server = server_layer(second)
        two = package(b, TAG, layers, server)
        checksum = archive_digest(a)
        require(one == two and checksum == archive_digest(b), "rebuild_mismatch")
        # A unique local tag avoids overwriting an operator's existing image.
        tag = "pam-local/pachd-check:" + secrets.token_hex(16)
        test = root / "test.tar"
        require(package(test, tag, layers, server) == one, "unexpected_smoke_content")
        smoke(test, tag, one["config"])
        if output is not None:
            publish(a, output, checksum)
        return dict(schema=1, status="verified", scope="offline_image_and_version_only", build=build,
                    release_index=INDEX, release_platform=PLATFORM, release_config=BASE_CONFIG,
                    export_manifest=BASE_MANIFEST, candidate=one, archive_sha256=checksum, version=VERSION,
                    assets=sorted(ASSETS), missing_postgres_tools=sorted(PG - files),
                    copies=2, metadata_flag_configured=True, metadata_enforcement_tested=False,
                    network="none", smoke_tag_removed=True, runner_removed=True, deployed=False, upstream_image_parity=False,
                    release_decision="hold", stage_authorized=False, production_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("--archive", type=Path, help="Save a new smoke-only OCI archive without overwriting")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = qualify(args.first, args.second, args.archive)
    except Exception:
        print(json.dumps(dict(status="blocked", reason="image_or_cleanup_unverified")))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
