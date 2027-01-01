"""Conversation orchestration. A verified planner job precedes each native dispatch.

The database contains public model settings and the ordered turn ledger. Only the
running process holds a provider credential. No datum can choose a URL, message,
role, input or tool. A pending native datum just opens the corresponding slot.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from threading import Event, Thread, Timer
from time import time
from uuid import uuid4

from . import platform_model as model, platform_autonomy as auto
from . import platform_chat_history as ledger
from .platform_chat_library import Library
from .chat_pps import PipelineError
from .platform_chat_pps import Graph
from .platform_config import CONFIG
from .platform_provider import Provider, ProviderError

_TERMINAL = {"completed", "interrupted", "failed", "cancelled"}
_ID = re.compile("[0-9a-f]{32}")
_LIBRARY = {"chat_connect", "chat_disconnect", "chat_use_connection", "chat_delete_connection",
            "chat_save_agent", "chat_delete_agent"}
_ACTIONS = _LIBRARY | {"chat_state", "chat_send", "chat_inspect", "chat_cancel", "chat_retry",
                       "chat_pause", "chat_resume", "chat_progress", "chat_branch", "chat_replay"}


def _current(s, cid):
    model._check(type(cid) is str and _ID.fullmatch(cid), "Invalid conversation.")
    value = s.get("_chats", {}).get(cid)
    model._check(value, "Unknown conversation.")
    return value


def _summary(turn):
    return {k: turn[k] for k in ("id", "status", "error", "answer", "message", "nodes", "round",
                                 "rounds", "calls", "budget", "events", "retry_of", "usage",
                                 "created_at", "finished_at", "deadline", "paused", "agents", "profile") if k in turn}


def _node(graph, name, needs):
    return dict(name=name, pipeline=graph.pipeline(name), needs=needs, status="waiting", commit=None,
                text="", usage=ledger.usage(), logs=[])


def _stop(turn, status, error):
    turn.update(status=status, error=error, finished_at=time(), paused=False)
    for node in turn["nodes"]:
        if node["status"] != "completed":
            node["status"] = status if node["status"] != "waiting" else "interrupted"
            node["finished_at"] = turn["finished_at"]


class Conversations:
    def __init__(self, manager):
        self.manager = manager
        self.library = Library(manager, Provider, self._mounted_key)
        self.gates = {}
        self.previews = {}  # Never persist incomplete text or checkpoint it as model history.
        self.slots = {}
        self.active = {}
        for chat in manager.state.get("_chats", {}).values():
            ledger.upgrade(chat)
            turn = chat["turns"][-1]
            if turn["status"] not in _TERMINAL:
                _stop(turn, "interrupted", "Manager restarted. Inspect the original jobs before starting a new turn.")
                model.event(manager.state, "controller", "chat_interrupted", turn["id"])

    @property
    def provider(self):
        return self.library.provider

    def _turn(self, turn, caps):
        preview = self.previews.get(turn["id"], "") if turn["status"] == "running" else ""
        return dict(_summary(turn), preview=preview, **caps[turn["id"]])

    def api(self, actor, action, args):
        model._check(action in _ACTIONS and actor in (model.HUMAN, model.CLIENT))
        if action in _LIBRARY:
            model._check(actor == model.HUMAN, "Manage connections and agents in Console.")
            if action == "chat_connect":
                return self.library.connect(args)
            return self.library.manage(action, args)
        with self.manager.lock:
            if action in {"chat_pause", "chat_resume", "chat_progress"}:
                model._check(actor == model.HUMAN, "Use Console for live controls.")
                model._fields(args, "conversation id")
                chat = _current(self.manager.state, args["conversation"])
                turn = chat["turns"][-1]
                model._check(turn["id"] == args["id"], "Select the latest turn.")
                if action == "chat_progress":
                    return deepcopy(self._turn(turn, ledger.available(chat)))
                return self._pause(chat["id"], turn, action == "chat_pause")
            if action in {"chat_branch", "chat_replay"}:
                model._check(actor == model.HUMAN, "Use Console to create a branch.")
                replay = action == "chat_replay"
                model._fields(args, "conversation id revision request_id" + ("" if replay else " message"),
                              "" if replay else "agents")
                chat = _current(self.manager.state, args["conversation"])
                old = next((t for t in chat["turns"] if t["id"] == args["id"]), None)
                model._check(old and old["status"] == "completed", "Choose a completed source turn.")
                source = dict(conversation=chat["id"], id=old["id"], mode="replay" if replay else "branch")
                params = dict(request_id=args["request_id"], revision=args["revision"],
                              message=old["message"] if replay else args["message"],
                              agents=(old if replay else args).get("agents", []))
                return self._send(actor, params, source=source, pinned=old if replay else None)
            if action == "chat_send":
                return self._send(actor, args)
            if action == "chat_cancel":
                model._fields(args, "conversation id")
                chat = _current(self.manager.state, args["conversation"])
                turn = chat["turns"][-1]
                model._check(turn["id"] == args["id"], "Only the latest turn can be cancelled.")
                if turn["status"] not in _TERMINAL:
                    self._cancel(chat["id"], turn["id"], "Cancelled by request.")
                    return dict(id=turn["id"], status="cancelling")
                return dict(id=turn["id"], status=turn["status"])
            if action == "chat_retry":
                model._fields(args, "conversation id request_id", "revision")
                chat = _current(self.manager.state, args["conversation"])
                old = next((t for t in chat["turns"] if t["id"] == args["id"]), None)
                model._check(old and old["status"] in {"failed", "interrupted", "cancelled"},
                             "Retry requires a failed, interrupted or cancelled turn.")
                return self._send(actor, dict(conversation=chat["id"], request_id=args["request_id"],
                                             revision=args.get("revision"), message=old["message"],
                                             agents=old.get("agents", [])), old["id"], pinned=old)
            if action == "chat_inspect":
                model._fields(args, "conversation id")
                chat = _current(self.manager.state, args["conversation"])
                for turn in chat["turns"]:
                    if turn["id"] == args["id"]:
                        nodes = [{k: v for k, v in n.items() if k not in ("text", "logs")} for n in turn["nodes"]]
                        return dict(id=turn["id"], conversation=chat["id"], status=turn["status"],
                                    nodes=deepcopy(nodes), answer=turn["answer"], failure=turn["error"],
                                    calls=turn.get("calls"), budget=turn.get("budget"), round=turn.get("round", 1),
                                    usage=turn.get("usage"), paused=turn.get("paused", False),
                                    console=self._url(chat["id"], turn["id"]))
                raise model.Rejected("Unknown model chat turn.")
            model._check(actor == model.HUMAN, "Use chat_inspect with the returned identifiers.")
            model._fields(args, optional="conversation")
            state = self.manager.state
            roster = sorted(state.get("_chats", {}).values(), key=lambda c: c["turns"][-1]["created_at"], reverse=True)
            rows = [dict(id=c["id"], title=c["title"], status=c["turns"][-1]["status"]) for c in roster]
            selected = None
            if "conversation" in args:
                model._check(type(args["conversation"]) is str)
                c = _current(state, args["conversation"])
                caps = ledger.available(c)
                selected = dict(id=c["id"], title=c["title"], memory=c.get("memory", {}), source=c.get("source"),
                                turns=[self._turn(t, caps) for t in c["turns"][-25:]])
            return deepcopy(dict(self.library.view(), conversations=rows, conversation=selected,
                                 sandbox=auto.sandbox.available()))

    @staticmethod
    def _mounted_key(settings):
        path = os.environ.get("PAM_CHAT_API_KEY_FILE")
        model._check(path and settings["endpoint"] == os.environ.get("PAM_CHAT_PRIVATE_ENDPOINT")
                     and settings["model"] == os.environ.get("PAM_CHAT_SECRET_MODEL"),
                     "The mounted credential is reserved for its configured endpoint and model.")
        try:
            key = Path(path).read_text(encoding="ascii").rstrip("\r\n")
        except (OSError, UnicodeError):
            raise model.Rejected("The mounted credential is unavailable.") from None
        model._check(key, "The mounted credential is empty.")
        return key

    def _pause(self, cid, turn, pause):
        tid = turn["id"]
        model._check(tid in self.gates and turn["status"] not in _TERMINAL | {"cancelling"},
                     "Only an active turn can be paused or resumed.")
        if turn["paused"] != pause:
            def mark(s):
                current = _current(s, cid)["turns"][-1]
                current["paused"] = pause
                current["events"].append("Pause requested" if pause else "Resumed")
                model.event(s, model.HUMAN, "chat_paused" if pause else "chat_resumed", tid)
            self.manager.change(mark)
            gate = self.gates[tid]
            if pause:
                gate.clear()
            else:
                gate.set()
        return dict(id=tid, paused=pause)

    @staticmethod
    def _url(cid, tid):
        return f"{CONFIG.origin}/manager/#chat/{cid}/{tid}"

    @staticmethod
    def _abort(graph):
        try:
            graph.abort()
        except (PipelineError, OSError, KeyError):
            # An incomplete or unconfirmed submission may not have a job yet.
            # The runner repeats scoped reconciliation when unwinding.
            pass

    def _cancel(self, cid, tid, reason):
        with self.manager.lock:
            if tid not in self.active:
                return
            stop, graph = self.active[tid]

            def mark(s):
                turn = _current(s, cid)["turns"][-1]
                if turn["id"] != tid or turn["status"] in _TERMINAL | {"cancelling"}:
                    return False
                turn.update(status="cancelling", error=reason, paused=False)
                model.event(s, "controller", "chat_cancelling", tid)
                return True

            if self.manager.change(mark):
                stop.set()
                self.gates[tid].set()
                self.previews.pop(tid, None)
                graph.aborted.set()
                # An existing wait-job subprocess can be blocked until PPS is
                # stopped. Do not make the HTTP caller or the joins wait for it.
                Thread(target=self._abort, args=(graph,), daemon=True).start()
                for (turn, _), slot in self.slots.items():
                    if turn == tid:
                        slot["ready"].set()

    def _send(self, actor, args, retry_of=None, *, source=None, pinned=None):
        model._fields(args, "request_id message", "conversation revision agents")
        refs = args.get("agents", [])
        model._check(type(refs) is list and (not refs or actor == model.HUMAN),
                     "Select saved agents in Console.")
        message = model._text(args["message"], 4000)
        request = model._key(args["request_id"])
        original = args.get("conversation", "")
        model._check(type(original) is str and (not original or _ID.fullmatch(original)))
        state = self.manager.state
        live = 0
        for c in state.get("_chats", {}).values():
            live += c["turns"][-1]["status"] not in _TERMINAL
            for prior in c["turns"]:
                if prior["request_id"] == request and prior["actor"] == actor:
                    model._check((prior["message"], prior["original"], prior.get("retry_of"),
                                  prior.get("_source"), prior.get("agents", []))
                                 == (message, original, retry_of, source, refs),
                                 "That request ID was used for a different message.")
                    return dict(conversation=c["id"], id=prior["id"], console=self._url(c["id"], prior["id"]))
        model._check(live < 2, "Two model conversations are active. Wait for one to finish.")
        model._check(self.provider is not None, "Test and save a model connection in Console first.")
        model._check(self.manager.pps and self.manager.pps.project == CONFIG.project,
                     "Manager publisher unavailable.")
        config = dict(auto.options({}, ""), **state["_chat_connection"])
        model._check(not config["code"] or auto.sandbox.available(), "Reconnect with an available sandbox.")
        if actor == model.HUMAN:
            model._check(args.get("revision") == config["revision"],
                         "The shared model connection changed. Check the new endpoint before sending.")
        binding = model._digest([config["endpoint"], config["model"]])
        templates = self._templates(refs, pinned, config)
        seed = {}
        history = []
        if original or source:
            prior = _current(state, original or source["conversation"])
            model._check(prior["binding"] == binding, "Reconnect the original model or start a new conversation.")
            if source:
                seed = ledger.fork(prior, source)
                history = seed["_context"]
            else:
                model._check(not retry_of or prior["turns"][-1]["id"] == retry_of,
                             "Only the latest turn can be retried.")
                model._check(prior["turns"][-1]["status"] in _TERMINAL, "Wait for the current turn to finish.")
                history = ledger.history(prior, prior["turns"])
        cid, tid = original or uuid4().hex, uuid4().hex
        graph = Graph(self.manager.pps, cid)
        now = time()
        turn = dict(id=tid, message=message, request_id=request, original=original, actor=actor,
                    status="queued", created_at=now, deadline=now + config["timeout"], paused=False,
                    answer="", error="", retry_of=retry_of, _source=source, agents=deepcopy(refs),
                    _templates=templates, usage=ledger.usage(), profile=config["name"],
                    round=1, rounds=[], calls=0, budget=config["budget"], events=[], nodes=[_node(graph, "planner", [])])

        def reserve(s):
            c = s.setdefault("_chats", {}).setdefault(cid, dict(id=cid, title=message[:72], binding=binding, turns=[], **seed))
            c["turns"].append(turn)
            model.event(s, actor, "chat_queued", tid)

        self.manager.change(reserve)
        self.active[tid] = Event(), graph
        self.gates[tid] = Event()
        self.gates[tid].set()
        self.manager.pool.submit(self._run, graph, cid, tid, message, history, config, self.provider)
        return dict(conversation=cid, id=tid, console=self._url(cid, tid))

    def _templates(self, refs, pinned, config):
        if not refs:
            return []
        if not pinned:
            return deepcopy(self.library.select(refs, config))
        # Retrying or replaying uses the original instructions even if a named
        # template was edited later. Always enforce the current permission limits.
        templates = pinned["_templates"]
        model._check(config["autonomous"] and len(templates) <= config["max_agents"],
                     "Use an autonomous connection with enough agent slots.")
        for item in templates:
            model._check(config["code"] or not item["tool"].startswith("run_"), "Enable sandbox execution.")
            model._check(config["steps"] >= 2 or item["tool"] == "text", "Allow two or more steps.")
        return deepcopy(templates)

    def datum(self, body):
        model._fields(body, "turn pipeline commit")
        model._check(all(type(s) is str for s in body.values()) and _ID.fullmatch(body["commit"]))
        with self.manager.lock:
            slot = self.slots.get((body["turn"], body["pipeline"]))
            if slot is None:
                # Rejected active jobs must fail, even after process recovery. Only obsolete
                # spec and maintenance commits are valid no-ops.
                for chat in self.manager.state.get("_chats", {}).values():
                    for turn in reversed(chat["turns"]):
                        if turn["id"] == body["turn"] and turn["status"] in {"failed", "interrupted", "cancelled", "cancelling"}:
                            if any(n["pipeline"] == body["pipeline"] and n["commit"] == body["commit"]
                                   for n in turn["nodes"]):
                                raise model.Rejected("This turn was interrupted.")
                return {"skip": True}
            if slot["commit"] is None:
                return None
            if slot["commit"] != body["commit"]:
                return {"skip": True}
            if self.active[body["turn"]][0].is_set():
                raise model.Rejected("This turn was interrupted.")
            slot["ready"].set()
            return slot.get("result")

    def _run(self, graph, cid, tid, message, history, config, provider):
        with self.manager.lock:
            stop, _ = self.active[tid]
            chat = _current(self.manager.state, cid)
            memory = chat.get("memory", {}).copy()
            workspaces = chat.get("_workspaces", {}).copy()
            turn = chat["turns"][-1]
            gate = self.gates[tid]
            templates = turn["_templates"]
            origin = chat.get("source")
            remaining = max(0, turn["deadline"] - time())
        timer = Timer(remaining, self._cancel, args=(cid, tid, "Turn time budget reached."))
        timer.daemon = True
        slots, cache = {}, {}
        autonomous = config["autonomous"]

        def check():
            if stop.is_set():
                raise PipelineError("Conversation stopped.")

        def boundary(admit=None):
            # A pause may be committing while an earlier wait sees an open
            # gate. Recheck under the same lock used by pause/cancel and
            # reserve the action there. Never wait or run external work under it.
            while True:
                gate.wait(0.5)
                with self.manager.lock:
                    check()
                    if gate.is_set():
                        return admit() if admit else None

        def change(fn):
            def apply(s):
                check()
                turn = _current(s, cid)["turns"][-1]
                model._check(turn["id"] == tid and turn["status"] not in _TERMINAL)
                return fn(s, turn)
            return self.manager.change(apply)

        def update(status=None, name=None, node_status=None, **fields):
            def apply(s, turn):
                if name:
                    node = next(n for n in turn["nodes"] if n["name"] == name)
                    if node_status:
                        node["status"] = node_status
                        if node_status == "executing":
                            node["started_at"] = time()
                        elif node_status in _TERMINAL:
                            node["finished_at"] = time()
                    node.update(fields)
                else:
                    turn.update(fields)
                if status:
                    turn["status"] = status
                    model.event(s, "controller", "chat_" + status, tid)
            change(apply)

        def log(name, event):
            def append(s, turn):
                turn["events"].append(f"{name} · {event}")
                node = next(n for n in turn["nodes"] if n["name"] == name)
                node.setdefault("activity", []).append(event)
            if event.startswith("MCP "):
                boundary(lambda: change(append))
            else:
                change(append)

        def output(name, stream, text):
            if not text:
                return

            def append(s, turn):
                node = next(n for n in turn["nodes"] if n["name"] == name)
                node["logs"].append(f"{stream} · {text[:2048]}")
            change(append)

        def inference(role, generate):
            def account(turn, counts=None):
                node = next(n for n in turn["nodes"] if n["name"] == role)
                for entry in (node, turn):
                    ledger.account(entry["usage"], config, counts)

            def charge(s, turn):
                if turn["calls"] >= config["budget"]:
                    raise ProviderError("Turn model call budget reached. Increase the limit or narrow the task.")
                turn["calls"] += 1
                turn["events"].append(f'{role} · Model call {turn["calls"]}')
                account(turn)

            def preview(delta):
                with self.manager.lock:
                    if tid in self.active and not stop.is_set():
                        self.previews[tid] = (self.previews.get(tid, "") + delta)[:12000]

            boundary(lambda: change(charge))
            check()
            client = provider.for_role(role, config, stop)
            counts = []
            client.on_usage = lambda incoming, outgoing: counts.append((incoming, outgoing))
            if role == "assistant" and config.get("stream"):
                client.on_delta = preview
            try:
                result = generate(client)
            finally:
                if counts:
                    # A cancellation can race the provider's terminal usage
                    # frame. Preserve reported spend but never release an answer.
                    def record(s):
                        turn = _current(s, cid)["turns"][-1]
                        if turn["id"] == tid:
                            account(turn, counts[0])
                    self.manager.change(record)
            check()
            return result

        def complete(role, messages):
            def call(client):
                if role not in ("assistant", "planner"):
                    client.schema = messages.schema
                return client._complete(messages, 3072, timeout=min(600, config["timeout"]))
            return inference(role, call)

        def submit(phase, names, **payload):
            def reserve_slots():
                for name in names:
                    self.slots[tid, graph.pipeline(name)] = slots[name] = dict(ready=Event(), commit=None)
            boundary(reserve_slots)
            commit = graph.submit(phase, dict(turn=tid, conversation=cid, **payload))
            with self.manager.lock:
                for name in names:
                    slots[name]["commit"] = commit
                    update(name=name, commit=commit)

        def execute(name, generate):
            slot = slots[name]
            check()
            if not slot["ready"].wait(config["timeout"]):
                raise PipelineError("No matching native datum.")
            check()
            boundary()
            update(name=name, node_status="executing", model=config["models"].get(name, config["model"]))
            result = generate()
            if result.child and name == "assistant":
                with self.manager.lock:
                    self.previews.pop(tid, None)
            with self.manager.lock:
                check()
                slot["result"] = {"text": result.text}
                if result.files:
                    slot["result"]["files"] = result.files
            update(name=name, node_status="verifying")
            graph.verify(name, slot["commit"], result.text, result.files or None)
            update(name=name, node_status="failed" if result.failed else "completed", text=result.text,
                   files=sorted(result.files))
            if result.failed:
                raise ProviderError(result.text)
            return result

        def fail(error):
            stop.set()
            self._abort(graph)

            def finish(s):
                turn = _current(s, cid)["turns"][-1]
                if turn["id"] == tid and turn["status"] not in _TERMINAL:
                    status = "cancelled" if turn["status"] == "cancelling" else "failed"
                    _stop(turn, status, turn["error"] or error)
                    model.event(s, "controller", "chat_" + status, tid)
            self.manager.change(finish)

        def dispatch(agents, number):
            parents = {p for a in agents for p in a["needs"]}
            leaves = [a["name"] for a in agents if a["name"] not in parents]
            plan = agents + [dict(name="assistant", task="", needs=leaves)]
            nodes = [_node(graph, a["name"], a["needs"] or ["planner"]) for a in plan]
            request = uuid4().hex

            def provision(s, turn):
                if number > 1:
                    turn["rounds"].append(dict(round=number - 1, nodes=turn["nodes"]))
                turn.update(round=number, round_id=request, nodes=turn["nodes"][:1] + nodes)
            boundary(lambda: change(provision))
            update("provisioning")
            boundary()
            graph.install(nodes)
            roles = [a["name"] for a in plan]
            submit("dispatch", roles, roles=roles, round_id=request, assignments=agents)
            update("running")
            results, failures = {}, []
            allow = not templates and number <= config["depth"] and len(agents) < config["max_agents"]

            def invoke(agent):
                name = agent["name"]
                try:
                    upstream = {p: results[p].result() for p in agent["needs"]}
                    inputs = {k: v.text for k, v in upstream.items()}

                    def generate():
                        if name in cache:
                            log(name, "Reusing verified result")
                            return cache[name]
                        if not autonomous:
                            return auto.Result(inference(name, lambda client: client.respond(
                                name, agent["task"], message, history, inputs)))
                        if name == "assistant":
                            children = [v.child for k, v in ((a["name"], results[a["name"]].result())
                                        for a in agents) if k not in cache and v.child]
                            if children:
                                return auto.Result(json.dumps({"next": children}, ensure_ascii=False))
                            return auto.synthesize(inputs, message, history, complete, allow, leaves, upstream)
                        files = auto.merge_files(workspaces.get(name, {}), upstream)
                        return auto.specialist(agent, inputs, memory.get(name, ""), files, config, message, history,
                                               stop, lambda event: log(name, event), complete, allow,
                                               {a["name"]: a["needs"] for a in agents},
                                               output=lambda k, v: output(name, k, v),
                                               explicit=bool(templates))

                    return execute(name, generate)
                except Exception as exc:
                    with self.manager.lock:
                        if not stop.is_set():
                            failures.append(exc)
                            stop.set()
                            gate.set()
                            for slot in slots.values():
                                slot["ready"].set()
                    raise

            with ThreadPoolExecutor(max_workers=4) as workers:
                for agent in plan:
                    results[agent["name"]] = workers.submit(invoke, agent)
                try:
                    answer = results["assistant"].result()
                except Exception:
                    if failures:
                        raise failures[0] from None
                    raise
            children = []
            for agent in agents:
                name = agent["name"]
                if name not in cache:
                    cache[name] = value = results[name].result()
                    if value.child:
                        children.append(value.child)
            if answer.child:
                children.append(answer.child)
            return answer.text, children

        def success(s, turn):
            chat = _current(s, cid)
            if autonomous:
                for name, result in cache.items():
                    if result.memory:
                        chat.setdefault("memory", {})[name] = result.memory
                    chat.setdefault("_workspaces", {})[name] = result.workspace
            turn["_checkpoint"] = ledger.checkpoint(chat)
            turn.update(status="completed", answer=answer, finished_at=time(), paused=False)
            model.event(s, "controller", "chat_completed", tid)

        try:
            timer.start()
            boundary(lambda: update("planning"))
            boundary()
            graph.install_root()
            metadata = {}
            if origin:
                metadata["source"] = origin
            if templates:
                metadata["agents"] = turn["agents"]
            submit("planner", ["planner"], message=message, model=config["models"].get("planner", config["model"]),
                   **metadata)
            agents = []

            def plan():
                if templates:
                    for item in templates:
                        needs = [agents[-1]["name"]] if agents else []
                        agents.append(dict(name=item["name"], task=item["instructions"],
                                           tool=item["tool"], needs=needs))
                    log("planner", "Using the selected team")
                    return auto.Result(json.dumps({"agents": agents}, ensure_ascii=False, sort_keys=True))
                for attempt in range(1 + (config["retries"] if autonomous else 0)):
                    try:
                        agents.extend(inference("planner", lambda client: client.plan(
                            message, history, config["max_agents"], autonomous=autonomous, code=config["code"])))
                        return auto.Result(json.dumps({"agents": agents}, ensure_ascii=False, sort_keys=True))
                    except auto.InvalidPlan:
                        if attempt == config["retries"] or not autonomous:
                            raise
                        log("planner", "Requesting a corrected plan")

            execute("planner", plan)
            number = 1
            while True:
                answer, children = dispatch(agents, number)
                if not children:
                    break
                if number > config["depth"] or len(agents) + len(children) > config["max_agents"]:
                    raise ProviderError("Delegation exceeded the configured agent or depth limit.")
                names = [a["name"] for a in agents + children]
                if len(names) != len(set(names)):
                    raise ProviderError("A delegated role already exists. Use a new role name.")
                agents.extend(children)
                number += 1
            boundary(lambda: change(success))
        except ProviderError as exc:
            fail(str(exc))
        except Exception:
            fail("Native pipeline execution could not be verified. Check the jobs and input commits in Console.")
        finally:
            timer.cancel()
            with self.manager.lock:
                self.active.pop(tid, None)
                self.gates.pop(tid, None)
                self.previews.pop(tid, None)
                for name in slots:
                    self.slots.pop((tid, graph.pipeline(name)), None)
