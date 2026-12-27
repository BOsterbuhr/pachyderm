"""An MCP host for the single-operator, authenticated Docker Desktop pilot."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import mcp_agents, mcp_llm, mcp_tools
from .chat import _DEFAULT_DATA, _forward
from .chat_native import publisher
from .chat_pps import PipelineError
from .mcp_adapter import serve_tools
from .mcp_history import digest, history, leaves
from .mcp_pps import NativeRun, name
from .mcp_tools import DAG, KEY, STATUS, Rejected


_CONSOLE = "http://localhost:4000/project/pam-chat"
_BUSY = ("queued", "running")


def _summary(run):
    return {k: run[k] for k in ("conversation", "request_id", "turn_id", "status", "commit", "error",
                                "input_repo", "started_at", "finished_at") if k in run}


def _details(run, step=None):
    selected = [step] if step else leaves(run)
    if step and step not in run["nodes"]:
        raise Rejected("No such active step in this run.")
    nodes = {}
    for key, node in run["nodes"].items():
        nodes[key] = {k: v for k, v in node.items() if k != "text" or key in selected}
    return dict(_summary(run), nodes=nodes)


class Host:
    """Run accepted work once, independently of the transport request timeout."""

    def __init__(self, root, pipeline, journal, executor):
        self.root, self.pipeline, self.journal, self.executor = root, pipeline, journal, executor
        self.cv = threading.Condition()
        self.sending = threading.Lock()

    def list_tools(self):
        return mcp_tools.tools()

    def _flush(self):
        # Never hold the state lock during a cluster round trip. Interrupted projections
        # can be written again at the same path. Agent execution is never replayed.
        with self.sending:
            for _ in range(8):
                with self.cv:
                    pending = self.journal.pending()
                if not pending:
                    return True
                try:
                    self.journal.mirror(self.pipeline, *pending)
                except PipelineError:
                    return False
                with self.cv, self.journal.db as db:
                    db.execute("UPDATE events SET sent=1 WHERE seq=?", (pending[0],))
            with self.cv:
                return self.journal.pending() is None

    def call_tool(self, tool, args):
        conv = args.get("conversation")
        if type(conv) is not str or not KEY.fullmatch(conv):
            conv = None
        fingerprint = digest([tool, args])
        launch = None
        with self.cv:
            try:
                mcp_tools.validate(tool, args)
                result, launch = self._dispatch(tool, args, fingerprint)
            except Rejected as exc:
                result = dict(error=str(exc))
            with self.journal.db:
                event = self.journal.event(conv, "call", tool=tool if tool in (
                    mcp_tools.RUN, STATUS, DAG, *mcp_tools.SHORTCUTS) else "unknown",
                    arguments_sha256=fingerprint, status=result.get("status", "rejected" if "error" in result else "read"),
                    result_sha256=digest(result))
                if "error" in result:
                    event["error"] = result["error"]
                if "turn_id" in result:
                    event.update(turn_id=result["turn_id"], request_id=result["request_id"])
                    if not launch:
                        event["parents"].append(result["turn_id"] + ":input")
                    if result.get("replayed"):
                        event["replayed"] = True
                if launch:
                    launch["event"] = event["id"]
                    event["input"] = dict(id=launch["turn_id"] + ":input", parents=[event["id"]],
                                          repo=launch["input_repo"], message_sha256=digest(launch["message"]))
                    self.journal.save(launch)
                self.journal.update(event)
            if launch:
                self.executor.submit(self._execute, launch)
        result.update(console=_CONSOLE, audit_repo=self.journal.repo, event_id=event["id"])
        if not self._flush():
            result["audit_pending"] = True
        return result

    def _dispatch(self, tool, args, fingerprint):
        conversation = args["conversation"]
        if tool == DAG:
            last = self.journal.get(conversation)
            page = self.journal.page(conversation, args.get("before", 2**53))
            if last:
                page.update(graph=last["graph"], latest=_details(last))
            return page, None
        request = args["request_id"]
        existing = self.journal.get(conversation, request)
        if tool == STATUS:
            if not existing:
                raise Rejected("Unknown request in this conversation.")
            deadline = time.monotonic() + args.get("wait_seconds", 0)
            while existing["status"] in _BUSY and (remaining := deadline - time.monotonic()) > 0:
                self.cv.wait(remaining)
                existing = self.journal.get(conversation, request)
            return _details(existing, args.get("step")), None
        if existing:
            if existing["fingerprint"] != fingerprint:
                raise Rejected("Request ID conflict. Inspect the original run before submitting different work.")
            return dict(_summary(existing), replayed=True), None
        last = self.journal.get(conversation)
        if last and last["status"] in _BUSY:
            raise Rejected("This conversation is busy. Poll its previous request first.")
        if self.journal.db.execute("SELECT count(*) FROM runs WHERE state IN ('running','queued')").fetchone()[0] >= 8:
            raise Rejected("The local worker queue is full.")
        graph, active = mcp_tools.plan(tool, args, last)
        cid = last["id"] if last else uuid4().hex
        tid = uuid4().hex
        nodes = {}
        for role in active:
            step = graph[role]
            nodes[role] = dict(id=tid + ":" + role, agent=step["agent"], pipeline=name(cid, role),
                               parents=[tid + ":" + p for p in step["needs"] or ["input"]],
                               status="waiting", verified=False)
        run = dict(id=cid, turn_id=tid, conversation=conversation, request_id=request, message=args["message"],
                   fingerprint=fingerprint, status="queued", graph=graph, active=active, nodes=nodes,
                   input_repo=name(cid, "in"), created_at=time.time())
        return dict(_summary(run), pipelines={k: v["pipeline"] for k, v in nodes.items()}), run

    def _save(self, run):
        with self.cv, self.journal.db:
            self.journal.save(run)
            self.cv.notify_all()

    def _compute(self, run, role, check):
        node = run["nodes"][role]
        parents = {p: run["nodes"][p] for p in run["graph"][role]["needs"]}
        record = {k: node[k] for k in ("id", "parents", "agent", "pipeline")}
        if any(not p["verified"] or p["status"] != "completed" for p in parents.values()):
            return dict(record, status="skipped", text="An upstream agent failed. No sandbox was launched.")
        attempt = uuid4().hex
        node.update(attempt_id=attempt, status="executing", started_at=time.time())
        self._save(run)
        agent = node["agent"]
        args = (self.root, attempt, agent, run["message"], {k: p["text"] for k, p in parents.items()})
        try:
            if agent in mcp_llm.AGENTS:
                reply = mcp_llm.invoke(*args, check)
            else:
                reply = mcp_agents.invoke(*args)
            result = dict(record, status="completed", **reply)
        except mcp_agents.AgentError as exc:
            result = dict(record, status="failed", text=str(exc))
        result.update(attempt_id=attempt, started_at=node["started_at"], finished_at=time.time())
        node["status"] = "verifying"
        self._save(run)
        return result

    def _execute(self, run):
        native = None
        state, error = "failed", None
        # Sibling datums can start listening as soon as their input is ready.
        # Reserve two minutes of the 20-minute worker timeout for finishing.
        deadline = time.monotonic() + 1080

        def check():
            if time.monotonic() > deadline:
                raise PipelineError("The local run deadline expired. Inspect the recorded jobs.")

        try:
            run.update(status="running", started_at=time.time())
            self._save(run)
            graph = {k: v["needs"] for k, v in run["graph"].items()}
            native = NativeRun(self.pipeline, graph)
            packet = {k: run[k] for k in ("id", "turn_id", "request_id", "conversation", "message",
                                           "graph", "active", "event")}
            run["commit"] = native.start(dict(packet, outputs={}), check)
            self._save(run)
            for role in run["active"]:
                node = run["nodes"][role]
                node["pipeline_version"], node["spec_commit"] = native.pins[role]
                record = native.step(role, check, lambda: self._compute(run, role, check))
                node.update(record, verified=True, job=run["commit"], commit=run["commit"], path="/output.txt")
                self._save(run)
            native.finish()
            if all(n["status"] == "completed" for n in run["nodes"].values()):
                state = "completed"
            else:
                error = "One or more agents failed. Inspect the step records and attempt IDs."
        except Exception as exc:
            error = (str(exc) if isinstance(exc, PipelineError) else
                     "Execution unconfirmed. Inspect the recorded jobs and sandbox attempts before retrying.")
            if native:
                if native.commit:
                    run["commit"] = native.commit
                try:
                    native.abort()
                except Exception:
                    error += " Job cancellation is unconfirmed."
        with self.cv, self.journal.db:
            self.journal.finish(run, state, error)
            self.cv.notify_all()
        self._flush()


def serve(args):
    if not KEY.fullmatch(args.workspace):
        print("Use a workspace identifier of 1–64 letters, digits, underscores or hyphens.", file=sys.stderr)
        return 2
    root = Path(args.runtime).expanduser().resolve() if args.runtime else _DEFAULT_DATA.parent
    try:
        with ExitStack() as stack:
            _, port = stack.enter_context(_forward("service/pachd", 30650, target=1650))
            pipeline, deployment = stack.enter_context(publisher(root, port))
            storage = root / "native" / ("mcp-" + args.workspace)
            journal = stack.enter_context(history(storage, deployment))
            executor = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            serve_tools(Host(root, pipeline, journal, executor))
        return 0
    except BlockingIOError:
        print("This MCP workspace is busy. Use a separate --workspace for another host.", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
        print("MCP unavailable. Check the Docker Desktop pilot, private pam-chat profile and workspace.", file=sys.stderr)
    except KeyboardInterrupt:
        return 0
    return 2
