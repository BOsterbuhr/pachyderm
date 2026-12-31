"""Single-writer, crash-fenced agent coordinator for a pinned Pachyderm project."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
import os
import re
import signal
from pathlib import Path
from threading import BoundedSemaphore, RLock
import time
from uuid import uuid4

from . import live_shell, mcp_agents, platform_model as model, platform_probe, platform_views
from .chat_bridge import _IMAGE
from .chat_persistent import _encoded
from .chat_pps import PipelineError, _json
from .platform_config import CONFIG
from .platform_conversations import Conversations
from .platform_pps import Deployment, InputPreflightError, provision_input, publisher

PRIVATE = Path("/private")
ACTIVE = {"dispatching", "executing", "verifying"}
STOP = {"completed", "failed", "cancelled", "interrupted"}


class Journal:
    """One JSON document per pilot, committed before acknowledging each transition."""

    def __init__(self):
        import psycopg

        self.db = psycopg.connect(user="manager", dbname="postgres", host="127.0.0.1",
                                  password=(PRIVATE / "password").read_text().strip(),
                                  autocommit=True, connect_timeout=3, options="-c statement_timeout=5000")
        if not self.db.execute("SELECT pg_try_advisory_lock(7652398)").fetchone()[0]:
            raise RuntimeError("Manager already attached")
        self.db.execute("CREATE TABLE IF NOT EXISTS manager_v1 (id int PRIMARY KEY, data json NOT NULL)")

    def load(self, binding=None):
        row = self.db.execute("SELECT data FROM manager_v1 WHERE id=1").fetchone()
        if row:
            if row[0].get("_binding") != binding:
                raise RuntimeError("Manager database belongs to a different deployment or pipeline configuration.")
            return row[0]
        seed = model.seed()
        if binding is not None:
            seed["_binding"] = binding
        return seed

    def save(self, state):
        data = json.dumps(state, allow_nan=False)
        try:
            self.db.execute("INSERT INTO manager_v1 VALUES(1, %s::json) "
                            "ON CONFLICT (id) DO UPDATE SET data=excluded.data", (data,))
        except Exception:
            # The write could have committed. A fresh process must read the database.
            os._exit(70)


def recoverable(run):
    unknown = [n for n in run["nodes"].values() if n["status"] == "unknown"]
    return bool(unknown and run["status"] == "interrupted"
                and all(n.get("commit") and n.get("_result") for n in unknown))


def public(value):
    if isinstance(value, dict):
        result = {k: public(v) for k, v in value.items() if not k.startswith("_")}
        if "nodes" in value and "conversation" in value and recoverable(value):
            result["recoverable"] = True
        return result
    if isinstance(value, list):
        return [public(v) for v in value]
    return value


def attempts(state):
    for run in reversed(state["runs"]):
        for node in run["nodes"].values():
            if node.get("attempt_id") and not node.get("reused_from"):
                yield run, node


def lookup(state, attempt):
    for run, node in attempts(state):
        if node["attempt_id"] == attempt:
            return run, node
    raise model.Rejected("Unknown attempt.")


def packet(run, node):
    parents = [run["nodes"][name] for name in node["needs"]]
    return dict(attempt_id=node["attempt_id"], run_id=run["id"], conversation=run["conversation"],
                request_id=run["request_id"], message=run["message"], memory=run.get("memory", ""),
                step=node["name"], agent=node["agent"], revision=node["revision"],
                kind=node["kind"], model=node["model"], instructions=node["instructions"],
                budget=node["budget"], inputs={p["name"]: p["text"] for p in parents if p.get("verified")},
                dependencies=[dict(step=p["name"], status=p["status"], pipeline=p.get("pipeline"),
                                   commit=p.get("commit"), sha256=p.get("output_sha256")) for p in parents])


def record(state, run, node, action):
    model.event(state, "controller", action, node["name"] + " / " + node["attempt_id"], run["id"])


def validate_result(result, run, node):
    if (type(result) is not dict or not mcp_agents._text(result.get("text"), 16000)
            or len(result["text"]) > 4000):
        raise model.Rejected("Invalid worker output.")
    if "error" in result:
        if result.keys() != {"text", "error"} or not mcp_agents._text(result["error"], 512):
            raise model.Rejected("Invalid worker failure.")
        return
    if (result.keys() - {"text", "sandbox", "model", "input_tokens", "output_tokens"}
            or result.get("model", node["model"]) != node["model"]
            or any(type(result.get(k, 0)) is not int or not 0 <= result.get(k, 0) <= bound
                   for k, bound in (("input_tokens", 8192), ("output_tokens", node["budget"])))):
        raise model.Rejected("Invalid worker metrics.")
    box = result.get("sandbox")
    if CONFIG.driver == "kubernetes":
        from .kube_sandbox import _digest, _request, valid_receipt

        if not valid_receipt(box, node["attempt_id"]):
            raise model.Rejected("Missing worker receipt.")
        try:
            request, _ = _request(packet(run, node))
        except (mcp_agents.AgentError, KeyError, TypeError, ValueError):
            raise model.Rejected("Invalid worker request.") from None
        if box["step_sha256"] != _digest(request):
            raise model.Rejected("Worker receipt does not match the dispatched step.")
        return
    if (type(box) is not dict or box.keys() != {"driver", "version", "image", "deleted", "revision",
            "sandbox_id", "attempt_id", "policy_sha256", "step_sha256"}
            or box["attempt_id"] != node["attempt_id"] or box["driver"] != "vm" or box["deleted"] is not True
            or box["image"] != _IMAGE or box["version"] != live_shell.VERSION
            or type(box["revision"]) is not int or box["revision"] < 1 or not live_shell._valid_id(box["sandbox_id"])
            or box["policy_sha256"] != sha256(live_shell._encode(live_shell._POLICY)).hexdigest()
            or type(box["step_sha256"]) is not str or not re.fullmatch("[a-f0-9]{64}", box["step_sha256"])):
        raise model.Rejected("Missing worker receipt.")


def interrupt(state, run, node, message):
    run.update(status="interrupted", error=message, finished_at=time.time())
    for other in run["nodes"].values():
        if other["status"] in ACTIVE:
            other.update(status="unknown", finished_at=time.time())
        elif other["status"] in ("waiting", "awaiting_approval"):
            other.update(status="cancelled")
    node["error"] = message
    record(state, run, node, "interrupted")


class Manager:
    def __init__(self, journal, pps, *, binding=None):
        self.journal, self.pps = journal, pps
        self.lock = RLock()
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.read_slots = BoundedSemaphore(2)
        self.busy = set()
        self.heartbeat = float("-inf")
        self.llama = False
        self.state = journal.load(binding) if binding is not None else journal.load()
        for repo in self.state.get("repos", []):
            # The write may have reached PFS before we lost the process.
            if repo["status"] == "publishing":
                repo["status"] = "checking"
        for run, node in attempts(self.state):
            if node["status"] == "dispatching":
                interrupt(self.state, run, node, "Input submission interrupted. Inspect the original attempt.")
        self.chats = Conversations(self)
        journal.save(self.state)

    def online(self):
        return time.monotonic() - self.heartbeat <= 15

    def change(self, operation):
        with self.lock:
            candidate = deepcopy(self.state)
            result = operation(candidate)
            if candidate != self.state:
                self.journal.save(candidate)
                self.state = candidate
            return result

    def recover(self, s, actor, args):
        run = model.apply(s, actor, "inspect", args)
        if actor != model.HUMAN or not recoverable(run):
            raise model.Rejected("Only a reviewer may recheck interrupted runs with complete receipts.")
        for n in run["nodes"].values():
            if n.get("attempt_id") in self.busy or not model._deployed(s, n):
                raise model.Rejected("Wait for pending work and check pinned revisions.")
            if n["status"] == "unknown":
                validate_result(n["_result"], run, n)
                n.update(status="verifying", _recheck_at=time.time())
                for field in ("error", "finished_at", "_aborted"):
                    n.pop(field, None)
            elif n["status"] == "cancelled":
                model._revoke(n)
                n.pop("finished_at", None)
                n["status"] = "waiting"
        run.update(status="paused")
        run.pop("finished_at", None)
        run.pop("error", None)
        model.event(s, actor, "recover", "Recheck committed outputs without new work", run["id"])
        return run

    def native_read(self, actor, action, args):
        """Authorize the exact resource under lock. Never wait for pachctl under that lock."""
        model._check(actor in (model.CLIENT, model.HUMAN), "Unauthorized identity.")
        model._check(type(args) is dict)
        node, refs = None, {}
        with self.lock:
            if action == "inspect_pipeline":
                model._fields(args, "pipeline")
                name = model._text(args["pipeline"], 63)
                pins = [a["pin"] for a in self.state["agents"] if a.get("pin", {}).get("pipeline") == name]
                model._check(len(pins) == 1, "Unknown managed pipeline.")
                pin = pins[0].copy()
            else:
                model._fields(args, "id step filename" if action == "get_file" else "id step")
                run = model._run(self.state, args["id"])
                node = public(model._node(run, args["step"]))
                model._check(node.get("commit"), "No confirmed commit yet. Check the run or its approval gate.")
                pin = node["pin"]
                owner = model.agent(self.state, node["agent"], node["revision"])
                model._check(pin == owner.get("pin"), "Pipeline pin changed.")
                refs = dict(id=run["id"], step=node["name"], manager_status=node["status"])
                if action == "get_file":
                    model._check(model._verified(node), "Only successful verified output files are available.")
        model._check(self.pps and self.pps.project == CONFIG.project, "Manager publisher unavailable.")
        model._check(self.read_slots.acquire(blocking=False), "Native reads busy. Retry this read later.")
        try:
            data = platform_probe.read(self.pps, action, pin, node, args.get("filename"))
            return dict(data, source="pachyderm", **refs)
        except PipelineError as exc:
            raise model.Rejected(str(exc)) from None
        finally:
            self.read_slots.release()

    def _context(self, actor):
        active = sum(n["status"] == "executing" and "_lease" in n for _, n in attempts(self.state))
        online = self.online()
        return dict(user=actor, console=CONFIG.origin + "/manager/", project=CONFIG.project,
                    native_reads=True, native_creation=True,
                    broker=dict(online=online, active=active), models=[
            dict(id="builtin", name="Kubernetes tools" if CONFIG.portable else "OpenShell tools",
                 available=online),
            dict(id=CONFIG.model, name=CONFIG.model if CONFIG.portable else "Llama 3.1 8B Instruct",
                 available=online and self.llama)])

    def api(self, actor, action, args):
        if action.startswith("chat_"):
            return self.chats.api(actor, action, args)
        if action == "target":
            model._check(actor in (model.CLIENT, model.HUMAN), "Unauthorized identity.")
            model._fields(args)
            # Portable publishers already checked the live deployment at startup.
            # The pilot has no stored deployment binding, so check its publisher.
            deployment = CONFIG.deployment
            if not deployment:
                model._check(self.pps and self.pps.project == CONFIG.project, "Manager publisher unavailable.")
                try:
                    deployment = _json(self.pps._run("inspect", "cluster", "--raw")).get("deployment_id")
                except PipelineError:
                    raise model.Rejected("Unable to verify the Manager deployment.") from None
            model._check(type(deployment) is str and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", deployment),
                         "Unknown Manager deployment.")
            return dict(project=CONFIG.project, deployment_id=deployment)
        if action in ("inspect_pipeline", "inspect_job", "inspect_commit", "get_file"):
            return self.native_read(actor, action, args)
        with self.lock:
            if action in platform_views.VIEWS:
                model._check(actor in (model.CLIENT, model.HUMAN), "Unauthorized identity.")
                # Project under lock without copying or returning unrelated run payloads.
                snapshot = dict(self.state, **self._context(actor))
                return platform_views.project_view(snapshot, action, args)
            if action == "recover":
                return public(self.change(lambda s: self.recover(s, actor, args)))
            answer = public(self.change(lambda s: model.apply(s, actor, action, args)))
            if action == "state":
                answer.update(self._context(actor))
            return answer

    def audit(self, body):
        tool, outcome, run_id = body["tool"], body["outcome"], body["run_id"]
        if (not re.fullmatch(r"(?:pachyderm_[a-z_]{1,40}|unknown)", tool)
                or outcome not in ("success", "error")
                or run_id is not None and not re.fullmatch("[0-9a-f]{32}", run_id)):
            raise model.Rejected("Invalid audit event.")
        self.change(lambda s: model.event(s, model.CLIENT, "mcp_" + outcome, tool, run_id))
        return {}

    def datum(self, body):
        def poll(s):
            run, n = lookup(s, body["attempt_id"])
            if (run["status"] in STOP or body["input_sha256"] != n["_digest"]
                    or body["pipeline"] != n["pipeline"]):
                raise model.Rejected("Stale datum.")
            if n["status"] == "dispatching":
                return None
            if body["commit"] != n.get("commit") or n["status"] not in ("executing", "verifying"):
                raise model.Rejected("Wrong commit.")
            if not n.get("_ready"):
                n["_ready"] = True
                record(s, run, n, "datum_ready")
            return n.get("_result")
        return self.change(poll)

    def worker(self, path, body):
        def operation(s):
            if path == "/claim":
                self.heartbeat, self.llama = time.monotonic(), body.get("llama") is True
                pending = body.get("pending", {})
                if type(pending) is not dict:
                    raise model.Rejected("Invalid worker heartbeat.")
                for _, item in attempts(s):
                    if (item["status"] == "executing" and item.get("_lease")
                            and pending.get(item["attempt_id"]) == item["_lease"]
                            and time.time() - item.get("_seen", 0) > 10):
                        item["_seen"] = time.time()
                if body.get("available") is True:
                    for run, n in attempts(s):
                        if (run["status"] in ("queued", "running") and n["status"] == "executing"
                                and n.get("_ready") and "_lease" not in n
                                and (n["model"] == "builtin" or self.llama)):
                            n["_lease"] = uuid4().hex
                            n["_seen"] = time.time()
                            record(s, run, n, "sandbox_claimed")
                            return dict(task=packet(run, n), lease=n["_lease"])
                return {}
            run, n = lookup(s, body["attempt_id"])
            if (not n.get("_lease") or n["_lease"] != body["lease"] or run["status"] in STOP):
                raise model.Rejected("Stale worker lease.")
            if path == "/abandon" and n["status"] == "executing":
                interrupt(s, run, n, "Worker could not supply a valid receipt.")
                return {}
            if path == "/check":
                return dict(active=n["status"] == "executing")
            if path != "/complete":
                raise model.Rejected("Invalid operation.")
            result = body["result"]
            validate_result(result, run, n)
            if n.get("_result") == result:
                return {}
            if n["status"] != "executing":
                raise model.Rejected("Worker already finished.")
            n.update(_result=result, status="verifying")
            record(s, run, n, "worker_returned")
            return {}
        return self.change(operation)

    def plan(self, s):
        jobs = []
        for repo in s.get("repos", []):
            if repo["status"] in ("creating", "checking"):
                op = "create_repo" if repo["status"] == "creating" else "check_repo"
                repo["status"] = "publishing"
                jobs.append((("repo", repo["name"], repo["_identity"]), op, repo))
        occupied = {n["pipeline"] for r, n in attempts(s) if n["status"] in ACTIVE}
        language_busy = any(n["model"] != "builtin" and n["status"] in ACTIVE for _, n in attempts(s))
        for a in s["agents"]:
            key = (a["name"], a["revision"])
            if a["status"] == "deploying" and key not in self.busy:
                jobs.append((key, "deploy", a))
        for run, n in attempts(s):
            key = n["attempt_id"]
            if n["status"] == "executing" and "_seen" in n and time.time() - n["_seen"] > 100:
                interrupt(s, run, n, "Worker lease expired. Check the original sandbox before retrying.")
            if n["status"] in ACTIVE and time.time() - n.get("_recheck_at", n["started_at"]) > 1170:
                interrupt(s, run, n, "Attempt expired. Inspect its original job before retrying.")
            if key in self.busy:
                continue
            if n["status"] == "verifying":
                jobs.append((key, "verify", n))
            elif n["status"] == "unknown" and n.get("commit") and not n.get("_aborted"):
                jobs.append((key, "abort", n))
        for run in reversed(s["runs"]):
            if run["status"] in STOP or run["status"] == "paused":
                continue
            ready = model.advance(s, run)
            for name in ready:
                n = run["nodes"][name]
                if (not self.online() or len(occupied) >= 3 or n["pipeline"] in occupied
                        or (n["model"] != "builtin" and (not self.llama or language_busy))):
                    continue
                if n["model"] != "builtin":
                    language_busy = True
                occupied.add(n["pipeline"])
                n.update(status="dispatching", attempt_id=uuid4().hex, started_at=time.time())
                data = packet(run, n)
                n["_digest"] = sha256(_encoded(data)).hexdigest()
                run["status"] = "running"
                record(s, run, n, "dispatching")
                jobs.append((n["attempt_id"], "start", dict(n, _packet=data)))
        return jobs

    def tick(self):
        with self.lock:
            for key, op, data in self.change(self.plan):
                self.busy.add(key)
                self.pool.submit(self.perform, key, op, deepcopy(data))

    def perform(self, key, op, data):
        if op in ("create_repo", "check_repo"):
            self._publish_repo(key, op, data)
            return
        try:
            name = data["name"] if op == "deploy" else data["agent"]
            with self.lock:
                item = model.agent(self.state, name, data["revision"])
                named = (item["input_repo"], item["_repo_id"]) if "input_repo" in item else None
            deploy = Deployment(self.pps, name, data["revision"], named=named)
            if op == "deploy":
                result = deploy.deploy()
                if data.get("pin") and result != data["pin"]:
                    raise PipelineError("Agent pipeline changed.")
            elif op == "start":
                with self.lock:
                    run, node = lookup(self.state, key)
                    if run["status"] in STOP or node["status"] != "dispatching":
                        self.busy.discard(key)
                        return
                result = deploy.start(data["_packet"], data["pin"])
            elif op == "verify":
                # Retry read-only operations when pachctl loses a connection. Never
                # resubmit a commit or re-execute a guest on an ambiguous result.
                for delay in (0, 2, 5, 10):
                    if delay:
                        time.sleep(delay)
                    with self.lock:
                        if lookup(self.state, key)[0]["status"] in STOP:
                            self.busy.discard(key)
                            return
                    try:
                        deploy.verify(data["commit"], data["pin"], data["_result"])
                        break
                    except PipelineError as exc:
                        if delay == 10 or not str(exc).startswith("Pachyderm operation unavailable."):
                            raise
                result = True
            else:
                deploy.abort(data["commit"], data["pin"])
                result = True
            error = None
        except Exception as exc:
            result = None
            error = str(exc) if isinstance(exc, PipelineError) else "Native operation failed."
            print("Manager operation failed", op, type(exc).__name__, flush=True)

        def finish(s):
            if op == "deploy":
                a = model.agent(s, *key)
                if a["status"] == "deploying":
                    if error:
                        a.update(status="failed", error=error)
                    else:
                        a.pop("error", None)
                        a.update(status="deployed", pin=result)
                    model.event(s, "controller", a["status"], f"{key[0]} v{key[1]}")
                return
            run, n = lookup(s, key)
            if op == "abort":
                n["_aborted"] = True
                record(s, run, n, "stop_requested")
            elif op == "start" and result:
                n["commit"] = result
                if run["status"] not in STOP:
                    n["status"] = "executing"
                record(s, run, n, "input_committed")
            elif run["status"] in STOP:
                return
            elif error:
                interrupt(s, run, n, error)
            else:
                payload = n.pop("_result")
                n.pop("_lease", None)
                n.update(status="failed" if payload.get("error") else "completed", verified=True,
                         output_sha256=sha256(_encoded(payload)).hexdigest(), finished_at=time.time(),
                         text=payload["text"], tokens=payload.get("input_tokens", 0) + payload.get("output_tokens", 0),
                         cost=None if CONFIG.portable else 0)
                for field in ("sandbox", "error", "input_tokens", "output_tokens"):
                    if field in payload:
                        n[field] = payload[field]
                record(s, run, n, n["status"])
        with self.lock:
            try:
                self.change(finish)
            finally:
                self.busy.discard(key)

    def _publish_repo(self, key, op, data):
        # The name and the identity were durably reserved before scheduling.
        # Even a lost acknowledgement can only lead to a read-only check.
        try:
            provision_input(self.pps, data["name"], data["_identity"], create=op == "create_repo")
            status = "ready"
        except InputPreflightError:
            status = "preflight_failed"
        except Exception:
            status = "unconfirmed"

        def finish(s):
            repo = next(r for r in s["repos"] if r["_identity"] == data["_identity"])
            repo["status"] = status
            model.event(s, "controller", "repo_" + status, data["name"])
        with self.lock:
            try:
                self.change(finish)
            finally:
                self.busy.discard(key)


def main():
    from .platform_http import serve

    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    with publisher("/usr/local/bin/pachctl", PRIVATE / "config") as (pps, binding):
        for _ in range(60):
            try:
                journal = Journal()
                break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("Manager database unavailable.")
        service = Manager(journal, pps, binding=binding)
        serve(service)
        while True:
            service.tick()
            time.sleep(0.5)


if __name__ == "__main__":
    main()
