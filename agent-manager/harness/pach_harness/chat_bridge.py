"""Route one host-approved response to a running, pinned native worker."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
import select
import socket
import subprocess
import time

from . import chat_adapter as wire
from .chat_pps import PipelineError, _check


_IMAGE = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
_PROJECT = "pam-chat"


def spec(repo, parents, role, cid):
    from .chat_graph import live_name

    _check(repo == live_name(cid, "in") and parents and len(set(parents)) == len(parents))
    return worker_spec(live_name(cid, role), parents, role, cid, f"Harness conversation {cid} agent {role}")


def worker_spec(name, parents, role, cid, description):
    """Build the fixed adapter shared by chat and host-validated MCP graphs."""
    source = Path(wire.__file__).read_text(encoding="utf-8")
    resources = dict(cpu=0.015, memory="128Mi", disk="128Mi")
    inputs = [dict(pfs=dict(project=_PROJECT, repo=parent, repoType="user", name=f"p{i}",
                            branch="master", glob="/turn.json")) for i, parent in enumerate(sorted(parents))]
    # PPS sorts cross inputs by mount name. For wide fan-in, p10 precedes p2.
    inputs.sort(key=lambda item: item["pfs"]["name"])
    # Omitted autoscaling defaults to false. A true effective default is a spec mismatch.
    return dict(pipeline=dict(project=dict(name=_PROJECT), name=name),
                description=description,
                transform=dict(image=_IMAGE, cmd=["/usr/local/bin/python3", "-I", "-S", "-B", "-c",
                                                 source, cid, role, str(len(inputs))]),
                input=inputs[0] if len(inputs) == 1 else dict(cross=inputs),
                parallelismSpec=dict(constant="1"), outputBranch="master", datumTries="1",
                reprocessSpec="every_job", schedulingSpec=dict(nodeSelector={"kubernetes.io/hostname": "desktop-worker"}),
                resourceRequests=resources.copy(), sidecarResourceRequests=resources.copy())


def _pod(name):
    from .chat import _PILOT

    labels = f"pipelineProject={_PROJECT},pipelineName={name},component=worker"
    lines = subprocess.check_output(
        [*_PILOT, "--request-timeout=4s", "get", "pods", "-l", labels,
         "--field-selector", "status.phase=Running", "-o",
         'jsonpath={range .items[*]}{.metadata.name}{" "}{.metadata.deletionTimestamp}{"\\n"}{end}'],
        text=True, timeout=6, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pods = [line.strip() for line in lines.splitlines() if re.fullmatch(r"[a-z0-9-]+ *", line)]
    # During a spec roll-out, wait for a single non-terminating worker.
    return pods[0] if len(pods) == 1 else None


_INVALID = (ValueError, TypeError, KeyError, AttributeError, RecursionError)


@contextmanager
def exchange(cid, role, commit, check, *, naming=None, _rebind=True):
    """Wait for the datum, then keep its connection open across host execution."""
    from .chat import ChatError, _forward
    from .chat_graph import live_name

    _check(wire._ID.fullmatch(cid) and wire._ROLE.fullmatch(role) and wire._ID.fullmatch(commit))
    name = (naming or live_name)(cid, role)
    identity = dict(id=cid, role=role, commit=commit)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        check()
        with ExitStack() as stack:
            try:
                pod = _pod(name)
                if not pod:
                    time.sleep(.5)
                    continue
                _, port = stack.enter_context(_forward("pod/" + pod, wire.PORT))
                conn = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=3))
                wire.send(conn, identity)
                hello = wire.receive(conn, min(deadline, time.monotonic() + 15), check)
            except (ChatError, subprocess.SubprocessError, OSError, EOFError):
                # A running pod may still be waiting for the datum or the upstream commit.
                time.sleep(.5)
                continue
            except _INVALID:
                raise PipelineError("Invalid agent handshake.") from None
            packet = hello.get("packet")
            _check(hello.get("identity") == identity and isinstance(packet, dict)
                   and packet.get("id") == cid and packet.get("commit") == commit
                   and isinstance(packet.get("turn_id"), str) and wire._ID.fullmatch(packet["turn_id"])
                   and isinstance(packet.get("active"), list) and role in packet["active"]
                   and isinstance(packet.get("outputs"), dict) and role not in packet["outputs"],
                   "The agent worker returned an unexpected turn.")
            tid = packet["turn_id"]
            pinned = wire.encode(packet)
            attempted = saved = False

            def respond(node):
                nonlocal attempted, saved
                _check(not attempted, "The agent response was already submitted.")
                check()
                attempted = True
                try:
                    wire.valid_node(node, tid)
                    # PPS may restart a datum while the Mac is generating a long reply.
                    # Only rebind before sending even one byte of the response. Never
                    # retry an uncertain send, rerun inference, or accept changed input.
                    if _rebind and _closed(conn):
                        with exchange(cid, role, commit, check, naming=naming, _rebind=False) as (fresh, deliver):
                            _check(wire.encode(fresh) == pinned, "The restarted worker input changed.")
                            deliver(node)
                        saved = True
                        return
                    conn.settimeout(15)
                    wire.send(conn, dict(identity=identity, node=node))
                    ack = wire.receive(conn, time.monotonic() + 15, check)
                except (OSError, EOFError, *_INVALID):
                    raise PipelineError("Could not confirm the agent response.") from None
                _check(ack == dict(saved=identity), "The agent response was not acknowledged.")
                saved = True

            # Never replay a response after submission.
            # Leaving without a response closes the socket and fails this datum.
            check()
            yield packet, respond
            _check(saved, "The agent exited without a response.")
            return
    raise PipelineError("Timed out waiting for the Pachyderm agent worker.")


def _closed(conn):
    if not select.select([conn], [], [], 0)[0]:
        return False
    try:
        data = conn.recv(1, socket.MSG_PEEK)
    except ConnectionResetError:
        return True
    _check(not data, "Unexpected agent data before submission.")
    return True
