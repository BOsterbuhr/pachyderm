"""One line per host-selected proposal in the authenticated synthetic pilot."""
from contextlib import closing, contextmanager, ExitStack
import fcntl
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys

from . import live_shell, native_dispatch, native_pilot
from .archive import _public, _review, _SECRET
from .catalog import validate_call
from .console import render
from .dispatch_demo import save
from .journal import Journal
from .live_pach import LivePach, RobotCredentials, _encode, _require, _sha
from .models import parse_json
from .pach_auth import _Parser, _read
from .pilot import IMAGE, TRANSFORM, PilotTree
from .reconcile import Observer, save_binding
from .store import Store
from .tree import _visible

_LIMIT = 4096
_WRITERS = {"a1", "a4", "a6"}
_PRIVATE = (_SECRET.pattern + r"|[A-Za-z0-9]{32}|sk-[A-Za-z0-9_-]{12,}|://|"
            r"\b(?:password|secret|token|authorization|api[-_ ]?key)\b")


def _validate(packet):
    """Run identically on the host and inside the isolated Python guest."""
    request = packet["proposal"]
    if (not isinstance(request, dict) or request.keys() != {"step_id", "tool", "args", "reason"}
            or request["step_id"] != packet["step_id"] or type(request["tool"]) is not str
            or request["tool"] not in packet["tools"]):
        raise ValueError("Invalid proposal")
    tool, args = request["tool"], request["args"]
    if not isinstance(args, dict) or args.keys() != set(packet["tools"][tool]):
        raise ValueError("Invalid arguments")
    limits = {"reason": 240, "name": 48, "task": 512, "content": 2048, "result": 512}
    for key, value in dict(args, reason=request["reason"]).items():
        if (type(value) is not str or not value.strip() or len(value) > limits.get(key, 64)
                or not value.isascii() or re.search(_PRIVATE, value, re.I)
                or not all(c.isprintable() or (c == "\n" and key == "content") for c in value)):
            raise ValueError("Expected short public text")
        if key not in limits and value not in packet["options"][tool][key]:
            raise ValueError("Unavailable handle")
    return request


# The validator is shipped from this package only. The proposal is always stdin data.
_VALIDATOR = ("import json, re, sys\n_PRIVATE = " + repr(_PRIVATE) + "\n"
              + inspect.getsource(_validate) + "\nprint(json.dumps(_validate(json.load(sys.stdin))))\n")


def _agent(row):
    return {k: row[k] for k in ("id", "name", "status", "result")}


def _receipt(receipt, payload):
    expected = dict(driver="vm", gateway="pam-vm", workspace="default", image=IMAGE,
                    version=live_shell.VERSION, deleted=True,
                    step_sha256=_sha(live_shell._encode(dict(source=_VALIDATOR, payload=payload))),
                    policy_sha256=_sha(live_shell._encode(live_shell._POLICY)),
                    result=payload["proposal"])
    _require(_encode({k: receipt.get(k) for k in expected}) == _encode(expected)
             and live_shell._valid_id(receipt.get("sandbox_id"))
             and live_shell._valid_id(receipt.get("sandbox"))
             and type(receipt.get("revision")) is int and receipt["revision"] > 0,
             "Unverified VM response")
    return {key: receipt[key] for key in (*expected, "sandbox", "sandbox_id", "revision")
            if key != "result"}


class HostTree(PilotTree):
    """The host controls credentials, scope, native handles and the guest program."""

    @classmethod
    def open(cls, store, journal, shell, pach, free_m, access):
        if type(free_m) is not int or free_m not in (400, 600):
            raise ValueError("Unexpected synthetic quota")
        goal = (f"Review synthetic CHG-1842 for stage-01/shop/cart from 3 to 5 replicas, "
                f"250m CPU each, {free_m}m free. Delegate a capacity check, publish the review, "
                "verify review-notes and report HOLD or PASS. No deployment.")
        profile = dict(host_step=1, project=pach.project, image=IMAGE, transform=TRANSFORM)
        tree = cls.create(store, goal, pach.project, profile=profile, budget=32)
        tree.journal, tree.shell, tree.pach, tree.access = journal, shell, pach, access
        return tree

    def _view(self):
        version, context = self.context()
        if context is None:
            return version, None, {}
        _require(context["remaining"] > 0, "Turn budget exhausted")
        current, state = self.store.load(self.run_id)
        _require(version == current, "Stale checkpoint")
        agent = context["agent"]
        actor = agent["id"]
        scope = _visible(state, agent)
        files = {f"c{i}": item for i, item in enumerate(state["artifacts"], 1)
                 if item["agent_id"] in scope}
        jobs = {f"j{i}": item for i, item in enumerate(state["jobs"], 1)
                if item["agent_id"] in scope}
        aliases = {row["id"]: name for name, row in files.items()}
        own = [k for k, v in files.items() if v["agent_id"] == actor and v["path"] == "/report.md"]
        children = sorted(scope - {actor})
        tools = {name: list(args) for name, args in context["tools"].items()}
        if actor not in _WRITERS or own:
            tools.pop("pfs_put")
        if not own or any(j["agent_id"] == actor for j in jobs.values()):
            tools.pop("pps_run")
        if not files:
            tools.pop("pfs_get")
        if not jobs:
            tools.pop("pps_inspect")
        options = dict(pfs_put=dict(path=["/report.md"]), pfs_get=dict(commit=list(files)),
                       pps_run=dict(pipeline=["review-notes"], commit=own),
                       pps_inspect=dict(job=list(jobs)))
        for name in ("inspect_agent", "wait_agent", "cancel_agent"):
            if children:
                options[name] = dict(id=children)
            else:
                tools.pop(name)

        step_id = _sha(_encode(dict(schema=1, run=self.run_id, actor=actor, turn=version + 1)))[:32]
        frame = dict(schema=1, step_id=step_id, turn=version + 1, remaining=context["remaining"],
                     agent=dict(_agent(agent), task=agent["task"]),
                     children=[_agent(a) for a in context["children"]],
                     tools=tools, options={k: v for k, v in options.items() if k in tools},
                     files={k: dict(owner=v["agent_id"], path=v["path"]) for k, v in files.items()},
                     jobs={k: dict(owner=v["agent_id"], status=v["status"],
                                   output_commit=aliases[v["output_commit"]]) for k, v in jobs.items()})
        if context["history"]:
            last = context["history"][-1]
            tool, result = last["tool"], last["result"]
            frame["last"] = dict(tool=tool)
            if tool == "pfs_get":
                if result["path"] == "/report.md":
                    frame["last"]["content"] = result["content"]
                else:
                    packet = json.loads(result["content"])
                    frame["last"].update(lines=packet["lines"], words=packet["words"],
                                         source_commit=aliases[packet["source_commit"]])
            elif tool in ("inspect_agent", "wait_agent", "cancel_agent"):
                frame["last"]["agent"] = _agent(context["wait_result"] or result)
            elif tool == "list_agents":
                frame["last"]["agents"] = [_agent(a) for a in result["agents"]]
        return version, frame, {k: v["id"] for k, v in (files | jobs).items()}

    def prompt(self):
        return self._view()[1]

    def step(self, proposal):
        version, frame, handles = self._view()
        if frame is None:
            raise ValueError("Completed tree")
        packet = dict(step_id=frame["step_id"], tools=frame["tools"], options=frame["options"],
                      proposal=proposal)
        _validate(packet)
        args = proposal["args"].copy()
        for field in ("commit", "job"):
            if field in args:
                args[field] = handles[args[field]]
        if proposal["tool"] == "spawn_agent":
            if any(a["name"] == args["name"] for a in self.snapshot()["agents"]):
                raise ValueError("Duplicate name")
        call = validate_call(dict(tool=proposal["tool"], args=args, reason=proposal["reason"]),
                             self.context()[1]["tools"], live=True)
        with self.store.claim(self.run_id, version, duration=900) as lease:
            _require(lease, "Stale or busy turn")
            self.lease, self.owner, self.turn = lease, frame["agent"]["id"], version + 1
            result = self._invoke("sandbox", dict(source=_sha(_VALIDATOR.encode()), payload=packet),
                                  lambda: self.shell(frame["step_id"]).run(
                                      source=_VALIDATOR, payload=packet))
            receipt = _receipt(result, packet)
            _require(all(r["sandbox_id"] != receipt["sandbox_id"]
                         for r in self.snapshot()["sandbox_receipts"]), "Reused VM")
            self.receipt = dict(receipt, agent_id=self.owner, seq=self.turn, step_id=frame["step_id"])
            self.apply(version, call, lease=lease)

    def _operation(self, state, actor, tool, args):
        if not tool.startswith(("pfs_", "pps_")):
            return super()._operation(state, actor, tool, args)
        readers = {"review-notes"}
        if tool in ("pps_inspect", "pfs_get"):
            readers.add("tasks")
        if tool == "pps_run":
            readers.add("evidence-" + actor["id"])
        elif tool == "pfs_get":
            readers.add(next(a["repo"] for a in state["artifacts"] if a["id"] == args["commit"]))
        with self.access(tool, readers) as credentials:
            self.pach._credentials = credentials
            try:
                self.store.require_lease(self.run_id, self.turn - 1, self.lease)
                return super()._operation(state, actor, tool, args)
            finally:
                self.pach._credentials = None


@contextmanager
def _session(root, project, deployment, tool, readers):
    """Keep short-lived native credentials out of the wait for host proposals."""
    cli, current, admin = native_pilot._admin(root)
    _require(current == deployment and native_dispatch._TREE.fullmatch(project), "Changed deployment")
    allowed = {"tasks", "review-notes"} | {"evidence-" + a for a in _WRITERS}
    _require(readers <= allowed, "Unexpected repository")
    with native_pilot.robot(cli, admin) as (subject, token), ExitStack() as cleanup:
        if tool in ("provision", "pfs_put"):
            cleanup.callback(_read, cli, "auth", "set", "project", project, "none", subject, token=admin)
            _read(cli, "auth", "set", "project", project, "projectWriter", subject, token=admin)
            cleanup.callback(native_dispatch._remove_created_grants, cli, admin, subject, project)
        else:
            if tool == "pps_run":
                cleanup.callback(_read, cli, "auth", "set", "repo", "tasks", "none", subject,
                                 "--project", project, token=admin)
                _read(cli, "auth", "set", "repo", "tasks", "repoWriter", subject,
                      "--project", project, token=admin)
            for repo in sorted(readers):
                cleanup.enter_context(native_pilot._grant(cli, admin, subject, dict(project=project, repo=repo)))
        yield RobotCredentials(project=project, deployment_id=deployment,
                               principal=subject, session_token=token)


def _check_journal(tree):
    """Recovery accepts only fully checkpointed turns with complete host receipts."""
    snapshot = tree.snapshot()
    receipts = snapshot["sandbox_receipts"]
    expected = {"init": ("host", "provision")}
    for event, receipt in zip(snapshot["events"], receipts, strict=True):
        actor, seq = event["agent_id"], event["seq"]
        _require((actor, seq) == (receipt["agent_id"], receipt["seq"]) and receipt["deleted"] is True,
                 "Wrong VM receipt")
        for operation in ["sandbox"] + {"pfs_put": ["pfs_put"], "pps_run": ["publish", "wait"]}.get(
                event["tool"], []):
            expected[f"{seq}/{operation}"] = (actor, operation)
    events = tree.journal.events("pilot", tree.run_id)
    for status in ("intent", "completed"):
        seen = {e["call_id"]: (e["actor"], e["tool"]) for e in events if e["status"] == status}
        _require(seen == expected and len(events) == 2 * len(expected), "Unresolved journal")


def _readback(directory, tree):
    """Verify exact native bindings and repopulate the volatile transport cache."""
    snapshot = tree.snapshot()
    reports = [a for a in snapshot["artifacts"] if a["path"] == "/report.md"]
    readers = {"review-notes", "tasks"} | {a["repo"] for a in reports}
    pach = tree.pach
    with tree.access("readback", readers) as credentials:
        observer = Observer(pach.endpoint, project=pach.project, image=TRANSFORM,
                            node="desktop-worker", pachctl=pach.pachctl, credentials=credentials)
        if not snapshot["artifacts"]:
            _require(not list(directory.glob("binding-*.json"))
                     and observer._revision(allow_stopped=True) == pach._spec_id, "Unexpected binding")
            return
        observed = observer.reconcile(directory, include_bindings=True)
    expected = {}
    for item in snapshot["artifacts"]:
        repo = "tasks" if item["path"] == "/task.json" else item["repo"]
        expected[item["commit"]] = (repo, item["agent_id"], item["digest"])
    _require(observed["run_id"] == tree.run_id and observed["spec_commit"] == pach._spec_id
             and observed["verified_bindings"] == expected
             and observed["verified_jobs"] == [j["id"] for j in snapshot["jobs"]],
             "Native readback changed")
    for item in snapshot["artifacts"]:
        repo, _, sha = expected[item["commit"]]
        pach._bindings[repo, item["commit"]] = (len(item["content"].encode()), sha)
    pach._evidence_repos = {item["repo"] for item in reports}
    pach._evidence_bytes = sum(len(item["content"].encode()) for item in reports)


def _dialogue(tree, stream):
    for _ in range(64):  # Includes rejected proposals, separately from the durable turn budget.
        frame = tree.prompt()
        if frame is None:
            return True
        print(json.dumps(frame, separators=(",", ":")), flush=True)
        line = stream.readline(_LIMIT + 1)
        if not line:
            return False
        _require(len(line) <= _LIMIT and line.endswith(b"\n"), "Malformed proposal line")
        try:
            proposal = parse_json(line.decode("utf-8"))
            tree.step(proposal)
        except (ValueError, RecursionError):
            _check_journal(tree)  # Only an unspent proposal may be corrected.
            print('{"error":"invalid_or_stale_proposal"}', flush=True)
    raise RuntimeError("Too many invalid proposals")


def _resume(directory, tree, case):
    _require(_encode(native_pilot._private(directory / "host.json")) == _encode(case)
             and native_pilot._private(directory / "native-tree.json") ==
             dict(schema=1, project=tree.pach.project), "Changed case")
    _check_journal(tree)
    _public(tree.snapshot())
    _readback(directory, tree)


def run(root, project, free_m, resume, stream):
    _require(native_dispatch._TREE.fullmatch(project) and free_m in (400, 600), "Unexpected pilot")
    directory = root / project
    if not resume:
        directory.mkdir(mode=0o700)
    with ExitStack() as cleanup:
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        cleanup.callback(os.close, fd)
        info = os.fstat(fd)
        _require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "Unsafe case")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if resume:
            for name in ("tree.db", "calls.db"):
                info = (directory / name).lstat()
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0
                         and info.st_uid == os.getuid() and not info.st_mode & 0o077, "Missing state")
            saved = native_pilot._private(directory / "host.json")
        cli, deployment, admin = native_pilot._admin(root)

        def shell(step_id):
            return live_shell.LiveOpenShell(cli=root / "os10/bin/openshell", home=root / "home",
                                            gateway="pam-vm", driver="vm", image=IMAGE, attempt_id=step_id)

        def access(tool, readers):
            return _session(root, project, deployment, tool, readers)

        store = cleanup.enter_context(closing(Store(directory / "tree.db")))
        journal = cleanup.enter_context(closing(Journal(directory / "calls.db")))
        pach = LivePach("grpc://127.0.0.1:30650", project=project, image=TRANSFORM,
                        node="desktop-worker", pachctl=root / "bin/pachctl")
        tree = HostTree.open(store, journal, shell, pach, free_m, access)
        pach.before_upload = lambda *args: save_binding(
            directory, tree.run_id, tree.turn, tree.owner, *args)
        case = dict(schema=1, project=project, deployment=deployment, run_id=tree.run_id,
                    free_m=free_m, validator=_sha(_VALIDATOR.encode()))
        if resume:
            pach._spec_id = saved["spec"]
            _resume(directory, tree, dict(case, spec=pach._spec_id))
            _require(tree.prompt() is not None, "Terminal case")
            # Recheck the same pinned release immediately before restarting it.
            raw = _read(cli, "inspect", "pipeline", "review-notes", "--project", project,
                        "--raw", token=admin)
            info = native_pilot.auth._object(raw)
            _require(info["pipeline"] == pach._pipeline and info["version"] == "1"
                     and info["spec_commit"]["id"] == pach._spec_id, "Wrong pipeline")
            cleanup.callback(native_dispatch._stop_created_pipeline, root, project)
            if info.get("stopped"):
                _read(cli, "start", "pipeline", "review-notes", "--project", project, token=admin)
        else:
            shell(None).probe()
            _read(cli, "create", "project", project, token=admin)
            cleanup.callback(native_dispatch._stop_created_pipeline, root, project)
            save(directory / "native-tree.json", dict(schema=1, project=project))

            def provision():
                with access("provision", set()) as pach._credentials:
                    try:
                        pach.provision(existing_project=True)
                    finally:
                        pach._credentials = None
                return dict(project=project, spec=pach._spec_id)

            journal.invoke("pilot", tree.run_id, "host", "init", "provision", case, provision)
            save(directory / "host.json", dict(case, spec=pach._spec_id))
        del admin
        if not _dialogue(tree, stream):
            return dict(status="paused")
        _check_journal(tree)
        snapshot = tree.snapshot()
        _require(not _review(_public(snapshot))["gaps"], "Incomplete review")
        _readback(directory, tree)
        save(directory / "snapshot.json", snapshot)
        with (directory / "calls.json").open("x", encoding="utf-8") as output:
            json.dump(journal.events("pilot", tree.run_id), output)
        with (directory / "Pachyderm-Live-Console.html").open("x", encoding="utf-8") as output:
            output.write(render(snapshot))
        return dict(status="completed", turns=len(snapshot["events"]), jobs=len(snapshot["jobs"]),
                    agents=len(snapshot["agents"]), result=snapshot["agents"][0]["result"],
                    native_readback=bool(snapshot["artifacts"]), target_effect="unknown")


def main(argv=None):
    os.umask(0o077)
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native", action="store_true", required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--free-m", type=int, choices=(400, 600), required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = run(args.runtime.resolve(strict=True), args.project, args.free_m, args.resume, sys.stdin.buffer)
    except (RuntimeError, OSError, KeyError, TypeError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        print('{"status":"hold","reason":"unconfirmed_host_or_native_state"}', flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
