"""Serve the frozen Manager v1 step for one operator-admitted simulation."""
from contextlib import ExitStack, closing
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4

from . import dispatch_server as rpc
from .archive import _SECRET
from .companion import _Parser, _port, _require
from .controlled_steps import ControlledSteps
from .envelopes import VERSION, ProtocolError, _LIMIT, decode_request, host_step
from .host_adapter import HostAdapter, VERSION as TOOL_VERSION, _CALL_ID
from .journal import Journal, _canonical
from .native_identity import Principal
from .store import Store
from .tree import AgentTree, MAX_AGENTS, MAX_TURNS

_PATH = "/manager/v1/step"
_ERRORS = {400: "invalid_request", 403: "permission_denied", 409: "conflict",
           422: "tool_rejected", 503: "outcome_unknown"}


def _private(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and not info.st_mode & 0o077 and info.st_size > 0)
    return info.st_size


def _configuration(path):
    _require(_private(path) <= rpc._LIMIT)
    cfg = rpc._json(path.read_bytes())
    fields = {"schema", "key", "tenant", "project", "goal", "budget", "actors"}
    _require(type(cfg) is dict and cfg.keys() == fields and type(cfg["schema"]) is int and cfg["schema"] == 1
             and all(rpc._matches(rpc._LABEL, cfg[key]) for key in ("tenant", "project"))
             and rpc._matches(_CALL_ID, cfg["key"]) and type(cfg["goal"]) is str
             and 0 < len(cfg["goal"]) <= 4096 and cfg["goal"].strip() and not _SECRET.search(cfg["goal"])
             and type(cfg["budget"]) is int and 1 <= cfg["budget"] <= MAX_TURNS)
    actors = cfg["actors"]
    _require(type(actors) is dict and "a1" in actors
             and actors.keys() <= {f"a{i}" for i in range(1, MAX_AGENTS + 1)}
             and all(rpc._matches(rpc._SHA, pin) for pin in actors.values())
             and len(set(actors.values())) == len(actors))
    return cfg


def _check_history(store, journal, run_id, cfg):
    """Project the simulation into scratch memory without contacting a host or provider."""
    version, state = store.load(run_id)
    events = store.events(run_id)
    calls = journal._completed(cfg["tenant"], run_id)
    # Rejections consume a turn reservation but never advance the checkpoint.
    _require(len(calls) == cfg["budget"] - store.remaining(run_id))
    accepted = [row for row in calls if row["receipt"] != _canonical({"error": "tool_rejected"})]
    _require(len(accepted) == len(events) == version)
    histories = {actor: iter(turns) for actor, turns in state["history"].items()}
    # Only AgentTree's local simulation is supported. No adapters, credentials,
    # external tools or writes to either admitted database belong in this check.
    with closing(Store(":memory:")) as scratch:
        tree = AgentTree.create(scratch, cfg["goal"], cfg["key"], budget=cfg["budget"])
        for checkpoint, (row, event) in enumerate(zip(accepted, events), 1):
            actor = row["actor"]
            _require(actor in cfg["actors"] and event["seq"] == checkpoint
                     and event["agent_id"] == actor and event["tool"] == row["tool"])
            turn = next(histories[actor], None)
            _require(turn and turn.keys() == {"tool", "args", "reason", "result"}
                     and turn["tool"] == row["tool"] and turn["reason"] == event["detail"])
            call = dict(tool=turn["tool"], args=turn["args"], reason=turn["reason"])
            request = dict(version=TOOL_VERSION, checkpoint=checkpoint - 1, project=cfg["project"], **call)
            _require(sha256(_canonical(request).encode()).hexdigest() == row["args_sha256"])
            result = tree.apply(checkpoint - 1, call)
            receipt = dict(version=TOOL_VERSION, checkpoint=checkpoint, call_id=row["call_id"], result=result)
            _require(_canonical(receipt) == row["receipt"])
        # Every status, handle, result and scheduling decision must be explained
        # by the acknowledged turns. Only event timestamps differ on projection.
        _, projected = scratch.load(tree.run_id)
        _require(_canonical(projected) == _canonical(state))
        for expected, actual in zip(scratch.events(tree.run_id), events, strict=True):
            del expected["at"], actual["at"]
            _require(_canonical(expected) == _canonical(actual))


def _admit(cleanup, case, cfg, create):
    """One private directory, one listener and one immutable admission across restarts."""
    if create:
        case.mkdir(mode=0o700)
    fd = os.open(case, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    cleanup.callback(os.close, fd)
    info = os.fstat(fd)
    _require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fingerprint = sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    marker = case / "run.json"
    if not create:
        _require(_private(marker) <= 512)
        saved = rpc._json(marker.read_bytes())
        _require(saved["admission"] == fingerprint)
        for name in ("tree.db", "calls.db"):
            _private(case / name)
    store = cleanup.enter_context(closing(Store(case / "tree.db")))
    journal = cleanup.enter_context(closing(Journal(case / "calls.db")))
    manager = Principal(fingerprint, cfg["tenant"], cfg["project"], "manager", "robot:tool-host")
    settings = dict(store=store, journal=journal, manager=manager, key=cfg["key"],
                    goal=cfg["goal"], budget=cfg["budget"])
    # The startup adapter can only admit the tree. It cannot authorize a tool.
    root = HostAdapter(**settings, actor="a1", verify=lambda run, actor: None)
    record = dict(admission=fingerprint, run_id=root.run_id)
    if create:
        with marker.open("x", encoding="utf-8") as output:
            json.dump(record, output)
            output.flush()
            os.fsync(output.fileno())
    else:
        _require(saved == record)
        _check_history(store, journal, root.run_id, cfg)
    return root.run_id, settings


class ToolService(rpc.DispatchServer):
    def __init__(self, port, *, tls_dir, identity_policy, actors, run_id, settings):
        self.actors = {pin: actor for actor, pin in actors.items()}
        self.run_id, self.settings = run_id, settings
        super().__init__(("127.0.0.1", port), settings["store"],
                         identity_policy=identity_policy, tls_dir=tls_dir)
        self.RequestHandlerClass = _Handler

    def _actor(self, connection):
        manager = self.settings["manager"]
        try:
            # Reuse the dispatch service's manager-only permission and fresh pin + URI check.
            scope = self.authorize(connection, "bind")
            pin = sha256(connection.getpeercert(binary_form=True)).hexdigest()
            if scope == (manager.tenant, manager.project):
                return self.actors[pin]
        except (OSError, ValueError, RecursionError, KeyError):
            pass
        raise PermissionError("denied")

    def step(self, connection, request, raw, delivery_id):
        actor = self._actor(connection)
        if request["data"]["run_id"] != self.run_id:
            raise PermissionError("denied")

        def verify(run_id, expected):
            if (run_id, expected) != (self.run_id, self._actor(connection)):
                raise PermissionError("denied")
            return self.settings["manager"]

        if isinstance(self.store, ControlledSteps):
            return self.store.step(actor, verify, raw, delivery_id)
        adapter = HostAdapter(**self.settings, actor=actor, verify=verify)
        return host_step(adapter, raw, delivery_id=delivery_id)

    def handle_error(self, request, client_address):
        print("Step connection failed", file=sys.stderr)


class _Handler(rpc._Handler):
    def do_POST(self):
        if self.path != _PATH or self.requestline.split()[1] != _PATH:
            return self.send_error(404)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                or self.headers.get_all("Content-Type") != ["application/json"]
                or len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,6}", lengths[0])
                or int(lengths[0]) > _LIMIT):
            return self.send_error(400)
        raw = self.rfile.read(int(lengths[0]))
        if len(raw) != int(lengths[0]):
            return self.send_error(400)
        delivery = uuid4().hex
        try:
            message = decode_request(_PATH, raw)
        except ProtocolError:
            # Only echo an intact v1 correlation header. Never echo an invalid argument.
            try:
                message = rpc._json(raw)
            except (ValueError, RecursionError):
                return self.send_error(400)
            if (type(message) is not dict or message.get("version") != VERSION
                    or message.get("operation") != "step" or not rpc._matches(_CALL_ID, message.get("call_id"))):
                return self.send_error(400)
            status = 400
        else:
            try:
                response = self.server.step(self.connection, message, raw, delivery)
            except PermissionError:
                status = 403
            except ProtocolError:
                status = 503  # The operation may have committed before reply validation.
            except ValueError as exc:
                status = 422 if str(exc) == "tool_rejected" else 409
            except Exception:
                status = 503
            else:
                return self._reply(200, response)
        error = dict(version=VERSION, operation="step", call_id=message["call_id"],
                     delivery_id=delivery, code=_ERRORS[status])
        self._reply(status, json.dumps(error).encode())


def main(argv=None):
    os.umask(0o077)
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--tls-dir", type=Path, required=True)
    parser.add_argument("--identity-policy", type=Path, required=True)
    parser.add_argument("--admission", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--case", type=Path, help="Standalone simulation directory")
    source.add_argument("--control-db", type=Path, help="Existing companion database")
    parser.add_argument("--run-id", help="Companion root ID, required with --control-db")
    parser.add_argument("--revision", help="Companion revision pin, required with --control-db")
    parser.add_argument("--create", action="store_true", help="Create a case or bind an unused root, omit on restart")
    args = parser.parse_args(argv)
    try:
        port = _port(args.endpoint)
        _require(all(p.is_absolute() for p in (args.case or args.control_db, args.admission,
                                               args.tls_dir, args.identity_policy)))
        config = _configuration(args.admission)
        rpc._principals(args.identity_policy)
        with ExitStack() as cleanup:
            if args.control_db:
                _require(args.run_id and args.revision)
                steps = ControlledSteps(args.control_db, args.run_id, args.revision, config, create=args.create)
                run_id, settings = steps.run_id, dict(store=steps, manager=steps.manager)
            else:
                _require(args.run_id is None and args.revision is None)
                run_id, settings = _admit(cleanup, args.case, config, args.create)
            with ToolService(port, tls_dir=args.tls_dir, identity_policy=args.identity_policy,
                             actors=config["actors"], run_id=run_id, settings=settings) as server:
                print(json.dumps(dict(run_id=run_id)), flush=True)
                server.serve_forever()
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Step service unavailable. Verify the original case and trusted configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
