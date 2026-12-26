"""Bounded Console requests pulled by one authenticated local chat harness."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import re
import secrets
import threading
import time

from .studio_store import StudioError


_ID = re.compile("[a-f0-9]{32}")
_MODELS = {"llama-3.1-8b-instruct": "local_llama", "qwen-local": "local_qwen"}
_LEASE = 6
_WAIT = 4
_POLL = .4
_ERRORS = {
    "offline": "The local harness is offline. Start pam chat and refresh Console.",
    "stale": "This conversation or turn is unavailable in the connected harness.",
    "unknown": "The harness did not confirm the request. Check the conversation before retrying.",
    "busy": "The harness is handling another request. Try again in a moment.",
    "rejected": "The harness declined the request. Check the conversation and refresh.",
    "active": "Wait for the current answer or stop it first.",
    "duplicate": "Submission key was already used.",
    "publishing": "Publication has started. Follow the job in Console.",
    "full": "The model queue is full. Wait for a reply and try again.",
}


class Unconfirmed(StudioError):
    """Preserve the original command key when delivery is uncertain."""


def _id(value):
    return type(value) is str and _ID.fullmatch(value)


def _validate(action, body):
    if type(body) is dict:
        cid = body.get("conversation_id")
        if action == "stop" and body.keys() == {"conversation_id", "turn_id"}:
            if _id(cid) and _id(body["turn_id"]):
                return
        if action == "turns" and body.keys() == {"key", "conversation_id", "mode", "prompt"}:
            prompt = body["prompt"]
            if ((cid is None or _id(cid)) and _id(body["key"])
                    and body["mode"] in ("auto", "direct", "team", "code")
                    and type(prompt) is str and 0 < len(prompt) <= 4000 and prompt.strip()
                    and not re.search(r"[\x00\ud800-\udfff]", prompt)):
                return
    raise ValueError("Invalid conversation request.")


@dataclass
class _Request:
    action: str
    body: dict
    ticket: str = field(default_factory=lambda: secrets.token_hex(16))
    deadline: float = field(default_factory=lambda: time.monotonic() + _WAIT)
    sent: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None
    error: str = ""


class Commands:
    """Each request can be claimed once, only by the current unexpired session."""

    def __init__(self):
        self.lock = threading.Lock()
        self.session = self.model = ""
        self.ids = []
        self.expires = 0
        self.pending = None

    def _finish(self, error, result=None):
        item, self.pending = self.pending, None
        item.error, item.result = error, result
        item.done.set()

    def _expire(self):
        now = time.monotonic()
        if self.expires <= now:
            self.session = self.model = ""
            self.ids = []
        if self.pending and (not self.session or self.pending.deadline <= now):
            self._finish("unknown" if self.pending.sent else "offline")

    def status(self):
        with self.lock:
            self._expire()
            return dict(online=bool(self.session), model=self.model, conversations=self.ids.copy())

    def request(self, action, body):
        _validate(action, body)
        with self.lock:
            self._expire()
            if not self.session:
                raise StudioError(_ERRORS["offline"])
            if body["conversation_id"] is not None and body["conversation_id"] not in self.ids:
                raise StudioError(_ERRORS["stale"])
            if not self.pending:
                self.pending = _Request(action, body)
            item = self.pending
            if item.action != action or item.body != body:
                raise StudioError(_ERRORS["busy"])
        # No lock held while waiting. Concurrent retries share one acceptance.
        item.done.wait(max(0, item.deadline - time.monotonic()))
        with self.lock:
            if item is self.pending:
                self._finish("unknown" if item.sent else "offline")
            if item.error == "unknown":
                raise Unconfirmed(_ERRORS[item.error])
            if item.error:
                raise StudioError(_ERRORS[item.error])
            return item.result

    def _ack(self, reply):
        item = self.pending
        if not item or not item.sent or reply["ticket"] != item.ticket:
            return  # Late or repeated acknowledgement, never applied to a newer request.
        if reply.keys() == {"ticket", "error"} and reply["error"] in _ERRORS:
            return self._finish(reply["error"])
        result = reply["result"]
        if (reply.keys() != {"ticket", "result"} or result.keys() != {"id", "turn_id"}
                or not _id(result["id"]) or not _id(result["turn_id"])
                or item.body["conversation_id"] not in (None, result["id"])
                or item.body.get("turn_id", result["turn_id"]) != result["turn_id"]):
            raise ValueError
        self._finish("", result)

    def poll(self, data):
        """Private ingress only. Neither tickets nor session IDs go to the browser."""
        session = data["session"]
        if not _id(session):
            raise ValueError
        with self.lock:
            self._expire()
            if self.session and session != self.session:
                raise ValueError
            if data.keys() == {"session", "disconnect"} and data["disconnect"] is True:
                self.expires = 0
                self._expire()
                return {"command": None}
            model, ids = data["model"], data["conversations"]
            if (data.keys() != {"session", "model", "conversations", "reply"} or model not in _MODELS
                    or (self.session and model != self.model) or type(ids) is not list
                    or not all(_id(cid) for cid in ids) or len(set(ids)) != len(ids)):
                raise ValueError
            if data["reply"] is not None:
                self._ack(data["reply"])
            self.session, self.model, self.ids = session, model, ids
            self.expires = time.monotonic() + _LEASE
            item = self.pending
            if item and not item.sent:
                if item.body["conversation_id"] is not None and item.body["conversation_id"] not in ids:
                    self._finish("stale")
                else:
                    item.sent = True
                    return {"command": dict(ticket=item.ticket, action=item.action, body=item.body)}
            return {"command": None}


def _execute(chat, command):
    from .chat_store import ChatError

    ticket = command["ticket"]
    if command.keys() != {"ticket", "action", "body"} or not _id(ticket):
        raise ValueError
    action, body = command["action"], command["body"]
    try:
        _validate(action, body)
        cid = body["conversation_id"]
        if action == "turns":
            result = chat.accept(body)
        else:
            tid = body["turn_id"]
            latest = chat.detail(cid)["turns"][-1]
            if latest["id"] != tid or latest["status"] not in ("running", "queued", "publishing"):
                return dict(ticket=ticket, error="stale")
            chat.stop(cid, dict(turn_id=tid))
            result = dict(id=cid, turn_id=tid)
        return dict(ticket=ticket, result=result)
    except ChatError as exc:
        # Only enumerated codes cross the tunnel, never host diagnostics.
        code = next((key for key, text in _ERRORS.items() if str(exc) == text), "rejected")
        return dict(ticket=ticket, error=code)
    except Exception:
        return dict(ticket=ticket, error="unknown")


@contextmanager
def connect(sender, chat):
    """Pull typed requests over the existing tunnel. Never open a host listener."""
    from .chat_store import ChatError

    config = chat.config
    if (chat.remote or not chat.pipeline or chat.mirror is not sender or config.get("model") not in _MODELS
            or config.get(_MODELS[config["model"]]) is not True):
        raise ChatError("Console commands require a managed local model and a native chat connection.")
    session = secrets.token_hex(16)
    stop = threading.Event()

    def run():
        reply = None
        while not stop.is_set() and chat.worker.is_alive() and not chat.closing:
            try:
                state = chat.state()
                request = dict(session=session, model=state["model"], reply=reply,
                               conversations=[c["id"] for c in state["conversations"]])
                command = sender.poll(request)["command"]
                reply = None
                if command is not None and not stop.is_set():
                    reply = _execute(chat, command)
                    continue
            except Exception:
                # Reconnect on transient failures and retry only the acknowledgement.
                pass
            stop.wait(_POLL)
        try:
            sender.poll(dict(session=session, disconnect=True))
        except Exception:
            pass  # Expiry also closes the session on a lost tunnel.

    worker = threading.Thread(target=run, name="console-commands", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
