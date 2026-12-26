"""One synthetic case, a fresh project, one isolated OpenShell execution per turn."""
import argparse
from contextlib import closing, ExitStack
import os
import hashlib
import json
from pathlib import Path

from .catalog import validate_call
from .console import render
from .journal import Journal
from .live_pach import LivePach, _encode
from .live_shell import LiveOpenShell
from .store import Store
from .tree import AgentTree, _read, _visible, bounded
from .tree_fixture import GOAL

TRANSFORM = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
IMAGE = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
# Only this packaged fixture runs in the VM. Context is passed as data on stdin.
STEP = Path(__file__).with_name("tree_fixture.py").read_text(encoding="utf-8") + '''
import json, sys
_REPORT = "/report.md"
context = json.load(sys.stdin)
call = TreeFixture().next_call(context)
if context["agent"]["name"] in ("Capacity", "Recovery"):
    done = {entry["tool"]: entry["result"] for entry in context["history"]}
    if "pfs_put" not in done:
        call = _call("pfs_put", "Record the individual finding.", path=_REPORT,
                     content=call["args"]["result"])
    elif "pps_run" not in done:
        call = _call("pps_run", "Verify the finding packet via review-notes.",
                     pipeline="review-notes", commit=done["pfs_put"]["commit"])
print(json.dumps(call))
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PilotTree(AgentTree):
    @classmethod
    def start(cls, store, journal, shell, pach):
        tree = cls.create(store, GOAL, pach.project, profile={"pilot": pach.project})
        tree.journal, tree.shell, tree.pach = journal, shell, pach
        return tree

    def snapshot(self):
        version, state = self.store.load(self.run_id)
        return dict(run_id=self.run_id, mode="live-pilot", project=self.pach.project,
                    events=self.store.events(self.run_id)[:version],
                    sandbox_receipts=state.get("sandbox_receipts", []),
                    **{k: state[k] for k in ("agents", "goal", "jobs", "artifacts")})

    def _invoke(self, tool, args, work):
        def guarded():
            self.store.require_lease(self.run_id, self.turn - 1, self.lease)
            return work()

        return self.journal.invoke("pilot", self.run_id, self.owner, f"{self.turn}/{tool}",
                                   tool, args, guarded)

    def step(self):
        version, context = self.context()
        if context is None:
            return False
        if context["remaining"] <= 0:
            raise ValueError("Step budget exhausted")
        with self.store.claim(self.run_id, version, duration=900) as lease:
            if not lease:
                raise RuntimeError("Agent turn already in progress")
            self.lease = lease
            self.owner, self.turn = context["agent"]["id"], version + 1
            receipt = self._invoke("sandbox", dict(context=context, source=digest(STEP.encode())),
                                   lambda: self.shell.run(source=STEP, payload=context))
            call = receipt.pop("result")
            receipt.pop("endpoint", None)
            if receipt.get("deleted") is not True or not receipt.get("sandbox_id"):
                raise RuntimeError("Unresolved sandbox")
            self.store.require_lease(self.run_id, version, lease)
            if any(r["sandbox_id"] == receipt["sandbox_id"]
                   for r in self.snapshot()["sandbox_receipts"]):
                raise RuntimeError("Reused sandbox identity")
            call = validate_call(call, context["tools"], live=True)
            self.receipt = dict(receipt, agent_id=self.owner, seq=self.turn)
            self.apply(version, call, lease=lease)
        return True

    def verify_artifacts(self):
        """Validate checkpoint contents independently of the stored digest field."""
        seen = set()
        for item in self.snapshot()["artifacts"]:
            key = item["commit"]
            if (key != item["id"] or key in seen or item["project"] != self.pach.project
                    or (item["repo"], item["path"]) not in {
                        ("evidence-" + item["agent_id"], "/report.md"), ("review-notes", "/task.json")}
                    or type(item["content"]) is not str or digest(item["content"].encode()) != item["digest"]):
                raise ValueError("Corrupt or ambiguous checkpoint artifact")
            seen.add(key)

    def _record(self, state, repo, commit, path, raw, sha):
        if digest(raw) != sha or any(a["id"] == commit for a in state["artifacts"]):
            raise ValueError("Corrupt or ambiguous artifact")
        state["artifacts"].append(dict(id=commit, agent_id=self.owner, project=self.pach.project,
                                       repo=repo, commit=commit, path=path, content=raw.decode(),
                                       digest=sha))

    def _verify_job(self, job):
        receipt = self.pach.wait(job["input_commit"])
        if any(receipt[key] != job[key] for key in ("project", "pipeline", "pipeline_version",
                                                     "spec_commit", "sha256", "output_commit")):
            raise ValueError("PPS receipt changed")
        return receipt

    def _operation(self, s, actor, tool, args):
        aid = actor["id"]
        if aid != self.owner or s.get("project", self.pach.project) != self.pach.project:
            raise ValueError("Pilot caller mismatch")
        s.update(mode="live-pilot", project=self.pach.project)
        actor.update(sandbox_id=self.receipt["sandbox_id"], sandbox_deleted=True)
        s.setdefault("sandbox_receipts", []).append(self.receipt)
        scope = _visible(s, actor)
        if tool == "pfs_put":
            if args["path"] != "/report.md":
                raise ValueError("Only the report path is approved")
            raw = bounded(args["content"], 8192).encode()
            result = self._invoke(tool, args, lambda: self.pach.put_evidence(aid, raw))
            self._record(s, result["repo"], result["commit"], result["path"], raw, result["sha256"])
            return result, "pfs", f'Published {result["repo"]} at {result["commit"]}'
        if tool == "pps_run":
            src = _read(s["artifacts"], args["commit"], {aid})
            if args["pipeline"] != "review-notes" or src["repo"] != f"evidence-{aid}":
                raise ValueError("Unapproved pipeline or source")
            raw = self.pach.get_evidence(aid, src["commit"])
            if digest(raw) != src["digest"] or raw != src["content"].encode():
                raise ValueError("Report changed")
            packet = dict(schema=1, run_id=self.run_id, actor=aid, turn=self.turn,
                          source_commit=src["commit"], repo=src["repo"], sha256=src["digest"],
                          lines=len(raw.decode().splitlines()), words=len(raw.decode().split()))
            # Keep the exact input ID even if the observer loses a reply from PPS.
            commit = self._invoke("publish", packet,
                                  lambda: {"commit": self.pach.publish(packet)})["commit"]
            receipt = self._invoke("wait", {"commit": commit}, lambda: self.pach.wait(commit))
            if receipt["output"] != packet or receipt["job"] != commit or receipt["output_commit"] != commit:
                raise ValueError("Packet or commit mismatch")
            self._record(s, receipt["pipeline"], commit, receipt["output_path"],
                         _encode(packet), receipt["sha256"])
            job = {k: receipt[k] for k in ("project", "pipeline", "pipeline_version", "spec_commit",
                                           "output_commit", "sha256", "image", "data_total", "data_processed")}
            job.update(id=commit, agent_id=aid, source_commit=src["commit"], input_commit=commit,
                       status="success")
            s["jobs"].append(job)
            return dict(job=commit, output_commit=commit, status="success"), "pps", (
                f'Verified review-notes job {commit} for {src["commit"]}')
        if tool == "pps_inspect":
            job = _read(s["jobs"], args["job"], scope)
            self._verify_job(job)
            return job, "pps", f'Checked job {job["id"]}'
        if tool == "pfs_get":
            item = _read(s["artifacts"], args["commit"], scope)
            if item["repo"] == "review-notes":
                job = _read(s["jobs"], args["commit"], scope)
                raw = _encode(self._verify_job(job)["output"])
            else:
                raw = self.pach.get_evidence(item["agent_id"], item["commit"])
            if digest(raw) != item["digest"] or raw != item["content"].encode():
                raise ValueError("PFS read mismatch")
            return dict(item, content=raw.decode()), "pfs", f'Read {item["repo"]} at {item["commit"]}'
        return super()._operation(s, actor, tool, args)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native", action="store_true", required=True, help="Use a temporary writer on a fresh pilot tree")
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--node", default="desktop-worker")
    args = parser.parse_args()
    root = args.runtime.resolve(strict=True)
    shell = LiveOpenShell(cli=str(root / "os10/bin/openshell"), home=str(root / "home"),
                          gateway="pam-vm", driver="vm", image=IMAGE)
    from . import native_dispatch
    if not native_dispatch._TREE.fullmatch(args.project) or args.node != "desktop-worker":
        parser.error("Expected pam-tree- followed by ten lowercase hex digits on desktop-worker")
    shell.probe()
    with ExitStack() as cleanup:
        directory = root / args.project
        directory.mkdir(mode=0o700)
        (directory / "native-tree.json").write_bytes(_encode(dict(project=args.project, schema=1)))
        credentials = cleanup.enter_context(native_dispatch.session(
            root, args.project, provision=True, reports=True))
        pach = LivePach("grpc://127.0.0.1:30650", project=args.project, image=TRANSFORM,
                        node=args.node, pachctl=str(root / "bin/pachctl"), credentials=credentials)
        pach.probe()
        _execute(directory, shell, pach)


def _execute(directory, shell, pach):
    with closing(Store(directory / "tree.db")) as store, closing(Journal(directory / "calls.db")) as journal:
        tree = PilotTree.start(store, journal, shell, pach)
        from .reconcile import save_binding
        pach.before_upload = lambda *params: save_binding(
            directory, tree.run_id, tree.turn, tree.owner, *params)
        def provision():
            pach.provision(existing_project=True)
            return {"project": pach.project}

        journal.invoke("pilot", tree.run_id, "host", "init", "provision", {"project": pach.project}, provision)
        try:
            while tree.step():
                print(tree.turn, tree.owner, tree.snapshot()["events"][-1]["tool"], flush=True)
        finally:
            (directory / "calls.json").write_text(json.dumps(journal.events("pilot", tree.run_id), indent=2))
        snapshot = tree.snapshot()
        from .archive import _public, _review
        if (_review(_public(snapshot))["gaps"] or len(snapshot["agents"]) != 6 or len(snapshot["jobs"]) != 3 or
                any(a["status"] != "completed" for a in snapshot["agents"])):
            raise RuntimeError("Pilot incomplete")
        (directory / "snapshot.json").write_text(json.dumps(snapshot, indent=2))
        (directory / "Pachyderm-Live-Console.html").write_text(render(snapshot))
        print(snapshot["agents"][0]["result"])


if __name__ == "__main__":
    main()
