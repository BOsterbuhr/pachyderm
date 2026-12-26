"""Read back recorded commits after process exit, without authorizing a new delivery."""
import argparse
import json
import os
from pathlib import Path
import re

from .live_pach import (LivePach, PachError, RobotCredentials, _encode, _evidence_repo,
                        _id, _json, _require)


def save_binding(directory, run_id, turn, actor, project, spec, repo, commit, size, sha256):
    """One single-writer record per turn. Fail closed before uploading any bytes."""
    row = dict(run_id=run_id, turn=turn, actor=actor, project=project, spec=spec,
               repo=repo, commit=commit, size=size, sha256=sha256)
    with (directory / f"binding-{turn:03d}.json").open("xb") as stream:
        stream.write(_encode(row))
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Observer(LivePach):
    """No project creation, publication, reruns, or changes to journal state."""

    @staticmethod
    def _allowed(args):
        pinned = r"(?:tasks|review-notes|evidence-a(?:[1-9]|10))@[a-f0-9]{32}"
        match args:
            case ("version", "--raw", "--timeout", "5s") | ("inspect", "pipeline", "review-notes", "--raw"):
                return True
            case ("inspect" | "wait", "commit", target, "--raw"):
                return re.fullmatch(pinned, target)
            case ("wait", "job", target, "--raw"):
                return re.fullmatch(r"review-notes@[a-f0-9]{32}", target)
            case ("list", "file", target, "--raw"):
                return re.fullmatch(pinned + ":/", target)
            case ("get", "file", target):
                return re.fullmatch(pinned + r":/(?:report\.md|task\.json)", target)
            case _:
                return False

    def _cmd(self, *args, data=b""):
        _require(not data and self._allowed(args), "Observer operation denied")
        return super()._cmd(*args)

    def reconcile(self, directory, *, include_bindings=False):
        self.probe()
        self._spec_id = self._revision(allow_stopped=True)
        reports, jobs, seen = {}, [], set()
        verified = {}
        paths = sorted(directory.glob("binding-*.json"))
        _require(paths, "No recorded bindings")
        run_id = None
        for path in paths:
            row = _json(path.read_bytes())
            actor, repo, commit = row["actor"], row["repo"], _id(row["commit"])
            _require(commit not in seen, "Duplicate commit binding")
            seen.add(commit)
            if run_id is None:
                run_id = row["run_id"]
            _require(row["project"] == self.project and row["spec"] == self._spec_id
                     and run_id and row["run_id"] == run_id
                     and type(row["turn"]) is int and 1 <= row["turn"] <= 200
                     and path.name == f'binding-{row["turn"]:03d}.json'
                     and repo in ("tasks", _evidence_repo(actor))
                     and type(row["size"]) is int and 0 < row["size"] <= 32768
                     and re.fullmatch(r"[a-f0-9]{64}", row["sha256"]), "Invalid binding")
            info = _json(self._cmd("inspect", "commit", f"{repo}@{commit}", "--raw"))
            _require(info.get("finished") and not info.get("error"),
                     "Unfinished or failed input. Reconcile without republishing.")
            binding = row["size"], row["sha256"]
            if repo == "tasks":
                self._read(repo, commit, "/task.json", binding)
                self._bindings[repo, commit] = binding
                receipt = self.wait(commit)
                packet = receipt["output"]
                source = reports.get(packet.get("source_commit"))
                _require(source and source["actor"] == actor, "Unexpected source owner")
                expected = dict(schema=1, actor=actor, turn=row["turn"], run_id=run_id,
                                source_commit=source["commit"], repo=source["repo"],
                                sha256=source["sha256"], words=source["words"], lines=source["lines"])
                _require(_encode(packet) == _encode(expected), "Unexpected packet content")
                jobs.append(commit)
            else:
                _, raw = self._read(repo, commit, "/report.md", binding)
                report = raw.decode()
                reports[commit] = dict(row, lines=len(report.splitlines()), words=len(report.split()))
            verified[commit] = (repo, actor, row["sha256"])
        # A prefix can be valid after a crash. Only the signed tree can attest its event coverage.
        return dict(run_id=run_id, project=self.project, spec_commit=self._spec_id,
                    verified_reports=list(reports), verified_jobs=jobs, scope="recorded bindings only",
                    **({"verified_bindings": verified} if include_bindings else {}))


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid readback arguments. See --help.")


def main(argv=None):
    from .pilot import TRANSFORM
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--node", default="desktop-worker")
    parser.add_argument("--credentials", type=Path, help="Private JSON file for the scoped pilot robot")
    args = parser.parse_args(argv)
    try:
        root = args.runtime.resolve(strict=True)
        robot = RobotCredentials.from_file(args.credentials) if args.credentials else None
        host = Observer("grpc://127.0.0.1:30650", project=args.project, image=TRANSFORM,
                        node=args.node, pachctl=str(root / "bin/pachctl"), credentials=robot)
        print(json.dumps(host.reconcile(root / host.project), indent=2))
    except (PachError, ValueError, TypeError, KeyError, OSError):
        raise SystemExit("Readback incomplete. Leave the original run on hold.") from None


if __name__ == "__main__":
    main()
