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
from threading import Event, Lock
from time import time
from uuid import uuid4

from . import platform_model as model
from .chat_pps import PipelineError
from .platform_chat_pps import Graph
from .platform_config import CONFIG
from .platform_provider import Provider, ProviderError

_TERMINAL = {"completed", "interrupted", "failed"}
_ID = re.compile("[0-9a-f]{32}")
_ACTIONS = {"chat_connect", "chat_disconnect", "chat_state", "chat_send", "chat_inspect"}


def _current(s, cid):
    model._check(type(cid) is str and _ID.fullmatch(cid), "Invalid conversation.")
    value = s.get("_chats", {}).get(cid)
    model._check(value, "Unknown conversation.")
    return value


def _summary(turn):
    return {k: turn[k] for k in ("id", "status", "error", "answer", "message", "nodes")}


def _node(graph, name, needs):
    return dict(name=name, pipeline=graph.pipeline(name), needs=needs, status="waiting", commit=None, text="")


def _stop(turn, status, error):
    turn.update(status=status, error=error, finished_at=time())
    for node in turn["nodes"]:
        if node["status"] != "completed":
            node["status"] = status if node["status"] != "waiting" else "interrupted"


class Conversations:
    def __init__(self, manager):
        self.manager = manager
        self.provider = None
        saved = manager.state.get("_chat_connection")
        if saved and saved.get("mounted"):
            try:
                self.provider = Provider(saved["endpoint"], saved["model"], self._mounted_key(saved))
            except (ProviderError, model.Rejected):
                pass  # A stale or missing Secret cannot silently become anonymous access.
        self.probe = Lock()
        self.slots = {}
        for chat in manager.state.get("_chats", {}).values():
            turn = chat["turns"][-1]
            if turn["status"] not in _TERMINAL:
                _stop(turn, "interrupted", "Manager restarted. Inspect the original jobs before starting a new turn.")
                model.event(manager.state, "controller", "chat_interrupted", turn["id"])

    def api(self, actor, action, args):
        model._check(action in _ACTIONS and actor in (model.HUMAN, model.CLIENT))
        if action == "chat_connect":
            model._check(actor == model.HUMAN, "Configure model connections in Console.")
            return self._connect(args)
        with self.manager.lock:
            if action == "chat_disconnect":
                model._check(actor == model.HUMAN, "Manage connections in Console.")
                model._fields(args, "revision")
                def forget(s):
                    model._check(args["revision"] == s.get("_chat_connection", {}).get("revision")
                                 and args["revision"], "The shared connection has changed.")
                    s.pop("_chat_connection")
                    model.event(s, actor, "chat_disconnected", "Disconnected the model")
                self.manager.change(forget)
                self.provider = None
                return {}
            if action == "chat_send":
                return self._send(actor, args)
            if action == "chat_inspect":
                model._fields(args, "conversation id")
                chat = _current(self.manager.state, args["conversation"])
                for turn in chat["turns"]:
                    if turn["id"] == args["id"]:
                        nodes = [{k: v for k, v in n.items() if k != "text"} for n in turn["nodes"]]
                        return dict(id=turn["id"], conversation=chat["id"], status=turn["status"],
                                    nodes=nodes, answer=turn["answer"], failure=turn["error"],
                                    console=self._url(chat["id"], turn["id"]))
                raise model.Rejected("Unknown model chat turn.")
            model._check(actor == model.HUMAN, "Use chat_inspect with the returned identifiers.")
            model._fields(args, optional="conversation")
            state = self.manager.state
            connection = state.get("_chat_connection")
            roster = sorted(state.get("_chats", {}).values(), key=lambda c: c["turns"][-1]["created_at"], reverse=True)
            rows = [dict(id=c["id"], title=c["title"], status=c["turns"][-1]["status"]) for c in roster]
            selected = None
            if "conversation" in args:
                model._check(type(args["conversation"]) is str)
                c = _current(state, args["conversation"])
                selected = dict(id=c["id"], title=c["title"], turns=[_summary(t) for t in c["turns"][-25:]])
            return deepcopy(dict(connection=dict(connection, ready=self.provider is not None) if connection else None,
                                 conversations=rows, conversation=selected))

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

    def _connect(self, args):
        model._fields(args, "name model endpoint max_agents", "api_key mounted")
        name = model._text(args["name"], 64).strip()
        endpoint = model._text(args["endpoint"], 512).strip()
        key = args.get("api_key", "")
        mounted = args.get("mounted", False)
        model._check(type(mounted) is bool and not (mounted and key), "Choose one authentication method.")
        if mounted:
            key = self._mounted_key(args)
        limit = args["max_agents"]
        model._check(type(limit) is int and 1 <= limit <= 8, "Choose 1 to 8 agents.")
        model._check(self.probe.acquire(blocking=False), "A connection test is already running.")
        try:
            provider = Provider(endpoint, args["model"], key)
            if key and any(key in value for value in (name, endpoint, args["model"])):
                raise model.Rejected("Keep the API key out of connection details.")
            provider.test()
            settings = dict(name=name, model=args["model"], endpoint=endpoint,
                            max_agents=limit, authenticated=bool(key), mounted=mounted, revision=uuid4().hex)

            def save(s):
                s["_chat_connection"] = settings
                model.event(s, model.HUMAN, "chat_connected", "Tested model connection")

            with self.manager.lock:
                self.manager.change(save)
                self.provider = provider
            return dict(connection=dict(settings, ready=True))
        except ProviderError as exc:
            raise model.Rejected(str(exc)) from None
        finally:
            self.probe.release()

    @staticmethod
    def _url(cid, tid):
        return f"{CONFIG.origin}/manager/#chat/{cid}/{tid}"

    def _send(self, actor, args):
        model._fields(args, "request_id message", "conversation revision")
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
                    model._check((prior["message"], prior["original"]) == (message, original),
                                 "That request ID was used for a different message.")
                    return dict(conversation=c["id"], id=prior["id"], console=self._url(c["id"], prior["id"]))
        model._check(live < 2, "Two model conversations are active. Wait for one to finish.")
        model._check(self.provider is not None, "Test and save a model connection in Console first.")
        model._check(self.manager.pps and self.manager.pps.project == CONFIG.project,
                     "Manager publisher unavailable.")
        config = state["_chat_connection"]
        if actor == model.HUMAN:
            model._check(args.get("revision") == config["revision"],
                         "The shared model connection changed. Check the new endpoint before sending.")
        binding = model._digest([config["endpoint"], config["model"]])
        history = []
        if original:
            prior = _current(state, original)
            model._check(prior["binding"] == binding, "Reconnect the original model or start a new conversation.")
            model._check(prior["turns"][-1]["status"] in _TERMINAL, "Wait for the current turn to finish.")
            for old in prior["turns"][-12:]:
                if old["status"] == "completed":
                    history.extend([dict(role="user", content=old["message"]),
                                    dict(role="assistant", content=old["answer"])])
        cid, tid = original or uuid4().hex, uuid4().hex
        graph = Graph(self.manager.pps, cid)
        turn = dict(id=tid, message=message, request_id=request, original=original, actor=actor,
                    status="queued", created_at=time(), answer="", error="", nodes=[_node(graph, "planner", [])])

        def reserve(s):
            c = s.setdefault("_chats", {}).setdefault(cid, dict(id=cid, title=message[:72], binding=binding, turns=[]))
            c["turns"].append(turn)
            model.event(s, actor, "chat_queued", tid)

        self.manager.change(reserve)
        self.manager.pool.submit(self._run, graph, cid, tid, message, history, config, self.provider)
        return dict(conversation=cid, id=tid, console=self._url(cid, tid))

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
                        if turn["id"] == body["turn"] and turn["status"] in {"failed", "interrupted"}:
                            if any(n["pipeline"] == body["pipeline"] and n["commit"] == body["commit"]
                                   for n in turn["nodes"]):
                                raise model.Rejected("This turn was interrupted.")
                return {"skip": True}
            if slot["commit"] is None:
                return None
            if slot["commit"] != body["commit"]:
                return {"skip": True}
            slot["ready"].set()
            return slot.get("result")

    def _run(self, graph, cid, tid, message, history, config, provider):
        stop = Event()
        slots = {}

        def update(status=None, new=None, name=None, node_status=None, **fields):
            def apply(s):
                turn = _current(s, cid)["turns"][-1]
                model._check(turn["id"] == tid and turn["status"] not in _TERMINAL)
                if new:
                    turn["nodes"].extend(new)
                if name:
                    node = next(n for n in turn["nodes"] if n["name"] == name)
                    if node_status:
                        node["status"] = node_status
                    node.update(fields)
                else:
                    turn.update(fields)
                if status:
                    turn["status"] = status
                    model.event(s, "controller", "chat_" + status, tid)
            self.manager.change(apply)

        def submit(phase, names, **payload):
            with self.manager.lock:
                for name in names:
                    self.slots[tid, graph.pipeline(name)] = slots[name] = dict(ready=Event(), commit=None)
            commit = graph.submit(phase, dict(turn=tid, conversation=cid, **payload))
            with self.manager.lock:
                for name in names:
                    slots[name]["commit"] = commit
                    update(name=name, commit=commit)

        def execute(name, generate):
            slot = slots[name]
            if stop.is_set() or not slot["ready"].wait(240) or stop.is_set():
                raise PipelineError("No matching native datum.")
            update(name=name, node_status="executing")
            text = generate()
            if stop.is_set():
                raise PipelineError("Conversation stopped.")
            with self.manager.lock:
                slot["result"] = {"text": text}
            update(name=name, node_status="verifying")
            graph.verify(name, slot["commit"], text)
            update(name=name, node_status="completed", text=text)
            return text

        def fail(error):
            stop.set()
            try:
                graph.abort()
            except Exception:
                pass
            def finish(s):
                turn = _current(s, cid)["turns"][-1]
                if turn["id"] == tid and turn["status"] not in _TERMINAL:
                    _stop(turn, "failed", error)
                    model.event(s, "controller", "chat_failed", tid)
            self.manager.change(finish)

        try:
            update("planning")
            graph.install_root()
            submit("planner", ["planner"], message=message, model=config["model"])
            agents = []

            def plan():
                agents.extend(provider.plan(message, history, config["max_agents"]))
                return json.dumps({"agents": agents}, ensure_ascii=False, sort_keys=True)

            execute("planner", plan)
            parents = {p for agent in agents for p in agent["needs"]}
            agents.append(dict(name="assistant", task="", needs=[a["name"] for a in agents if a["name"] not in parents]))
            nodes = [_node(graph, a["name"], a["needs"] or ["planner"]) for a in agents]
            update("provisioning", new=nodes)
            graph.install(nodes)
            roles = [a["name"] for a in agents]
            submit("dispatch", roles, roles=roles)
            update("running")
            results, failures = {}, []
            with ThreadPoolExecutor(max_workers=4) as workers:
                def invoke(agent):
                    try:
                        inputs = {p: results[p].result() for p in agent["needs"]}
                        return execute(agent["name"], lambda: provider.respond(
                            agent["name"], agent["task"], message, history, inputs))
                    except Exception as exc:
                        with self.manager.lock:
                            if not stop.is_set():
                                failures.append(exc)
                                stop.set()
                                for slot in slots.values():
                                    slot["ready"].set()
                        raise
                for agent in agents:
                    results[agent["name"]] = workers.submit(invoke, agent)
                try:
                    answer = results["assistant"].result()
                except Exception:
                    raise failures[0] from None
            update("completed", answer=answer, finished_at=time())
        except ProviderError as exc:
            fail(str(exc))
        except Exception:
            fail("Native pipeline execution could not be verified. Check the jobs and input commits in Console.")
        finally:
            with self.manager.lock:
                for name in slots:
                    self.slots.pop((tid, graph.pipeline(name)), None)
