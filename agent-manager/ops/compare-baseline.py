"""Compare the two pinned trees and cached release bytes without contacting a cluster."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

BASE = Path(__file__).resolve().parent
RELEASE = "e46c75a205974739a1299c9f6b9c913c0c953680"


def require(condition):
    if not condition:
        raise ValueError("Baseline mismatch")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def compare(repo, cache):
    lock = json.loads((BASE / "stack.lock.json").read_bytes())
    branch = lock["checkout"]
    require(re.fullmatch("[0-9a-f]{40}", branch))
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
               GOTOOLCHAIN="local", GOPROXY="off")

    def run(*cmd):
        return subprocess.check_output(cmd, text=True, timeout=45, env=env).strip()

    def git(*args):
        return run("git", "-C", str(repo), *args)

    require(git("rev-parse", "refs/tags/v2.12.2^{commit}") == RELEASE)
    require(git("rev-parse", branch + "^{commit}") == branch)
    require(git("diff", "--name-only", RELEASE, branch, "--", "*.proto", "go.mod", "go.sum") == "")
    a, b = map(int, git("rev-list", "--left-right", "--count", RELEASE + "..." + branch).split())
    paths = git("diff", "--name-only", RELEASE, branch).splitlines()
    clients = {k: git("rev-parse", v + ":src/client") for k, v in
               (("release", RELEASE), ("checkout", branch))}
    require("go 1.23.1" in git("show", RELEASE + ":go.mod").splitlines())
    assets = {a["file"]: a for a in lock["assets"]}
    cli_archive = assets["pachctl_2.12.2_darwin_arm64.zip"]
    chart = assets["pachyderm-2.12.2.tgz"]
    for asset in (cli_archive, chart):
        require(sha(cache / "downloads" / asset["file"]) == asset["sha256"])
    cli = cache / "bin/pachctl"
    with zipfile.ZipFile(cache / "downloads" / cli_archive["file"]) as z:
        with z.open(cli_archive["member"]) as member:
            expected = hashlib.file_digest(member, "sha256").hexdigest()
    require(sha(cli) == expected)
    binary = run("go", "version", "-m", str(cli)).splitlines()
    flags = {line.strip() for line in binary}
    require(binary[0].endswith(": go1.23.1") and "build\tvcs.revision=" + RELEASE in flags)
    require("build\tvcs.modified=true" in flags)
    return dict(schema=1, checkout=branch, release=RELEASE, checkout_only=b, release_only=a,
                changed_paths=paths, public_client_tree=clients, proto_and_go_modules_unchanged=True,
                client_module="github.com/pachyderm/pachyderm/v2", go_directive="1.23.1",
                cli_go_version="1.23.1", cli_vcs_modified=True, cli_sha256=expected,
                archive_sha256=cli_archive["sha256"], chart_sha256=chart["sha256"],
                patch_triage="release_engineer", production_support_assigned=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(compare(args.checkout.resolve(strict=True), args.runtime.resolve(strict=True)),
                     indent=2, sort_keys=True))
