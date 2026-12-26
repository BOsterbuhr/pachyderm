"""Read back recorded commits after process exit, without authorizing a new delivery."""
import argparse
import json
import os
from pathlib import Path
import re

from .live_pach import LivePach, PachError, _encode, _evidence_repo, _id, _json, _require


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

    def _cmd(self, *args, data=b""):
        _require(not data and args[:2] in {
            ("version", "--raw"), ("inspect", "pipeline"), ("inspect", "commit"),
            ("wait", "commit"), ("wait", "job"), ("list", "file"), ("get", "file")
        }, "Observer operation denied")
        return super()._cmd(*args)

    def reconcile(self, directory):
        self.probe()
        self._spec_id = self._revision()
        reports, jobs, seen = {}, [], set()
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
        # A prefix can be valid after a crash. Only the signed tree can attest its event coverage.
        return dict(run_id=run_id, project=self.project, spec_commit=self._spec_id,
                    verified_reports=list(reports), verified_jobs=jobs, scope="recorded bindings only")


def main():
    from .pilot import TRANSFORM
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--node", default="desktop-worker")
    args = parser.parse_args()
    root = args.runtime.resolve(strict=True)
    host = Observer("grpc://127.0.0.1:30650", project=args.project, image=TRANSFORM,
                    node=args.node, pachctl=str(root / "bin/pachctl"))
    try:
        print(json.dumps(host.reconcile(root / host.project), indent=2))
    except (PachError, ValueError, TypeError, KeyError, OSError) as exc:
        raise SystemExit("Readback incomplete. Leave the original run on hold.") from exc


if __name__ == "__main__":
    main()
