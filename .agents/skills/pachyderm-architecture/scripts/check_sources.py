"""Check local links and flag source files that differ from the reviewed commit.

Read-only. Exit 0 for current links, 1 for review, 2 for broken references.
"""

import os
import re
import subprocess
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
ROOT = SKILL.parents[2]
REFS = SKILL / "references"
REVISION = re.compile(r"^Verified at `([0-9a-f]{40})`\.$", re.MULTILINE)
LINK = re.compile(r"\]\(([^)\s]+)\)")


def git(*args):
    # A missing baseline in a shallow checkout should not trigger a fetch.
    return subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=ROOT, capture_output=True,
        env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
    )


def review_files(revision, sources):
    paths = sorted(sources)
    listing = git("ls-tree", "-r", "--name-only", "-z", revision, "--", *paths)
    diff = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--name-only", "-z", revision, "--", *paths)
    if listing.returncode or diff.returncode:
        return ["cannot compare against " + revision[:12] + " in this checkout"]
    tracked = set(os.fsdecode(listing.stdout).split("\0"))
    changed = set(os.fsdecode(diff.stdout).split("\0"))
    return sorted((sources - tracked) | (sources & changed))


def main():
    index = SKILL / "SKILL.md"
    docs = sorted(REFS.glob("*.md"))
    index_text = index.read_text(encoding="utf-8")
    status = 0
    for doc in [index, *docs]:
        text = doc.read_text(encoding="utf-8")
        errors, sources = [], set()
        links = LINK.findall(text)
        for link in links:
            path, _, anchor = link.partition("#")
            target = (doc.parent / path).resolve()
            if ROOT not in target.parents or not target.is_file():
                errors.append("missing or outside repository " + link)
                continue
            if anchor:
                match = re.fullmatch(r"L([1-9][0-9]*)", anchor)
                if not match or int(match[1]) > len(target.read_bytes().splitlines()):
                    errors.append("invalid line " + link)
            if SKILL not in target.parents and target != ROOT / "AGENTS.md":
                sources.add(target.relative_to(ROOT).as_posix())

        review = []
        if doc != index:
            revision = REVISION.search(text)
            if f"](references/{doc.name})" not in index_text:
                errors.append("not linked from SKILL.md")
            if not revision or not sources:
                errors.append("missing review revision or sources")
            else:
                review = review_files(revision[1], sources)
        elif not docs:
            errors.append("no references found")

        label = "BROKEN" if errors else "REVIEW" if review else "OK"
        print(f"{label} {doc.name} ({len(links)} links, {len(sources)} source files)")
        for issue in errors + review:
            print("  " + issue)
        status = max(status, 2 if errors else 1 if review else 0)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
