"""Run one credential-free agent in a fresh sandbox with a single inference callback."""
import json
import os
import re
import selectors
import time

from .chat_sandbox import SandboxError, _attached


_WALL = 960  # Enough for the 15-minute host turn. The guest only spends CPU on framing.
_IO = 15
_FRAME = 512 * 1024
_INVALID = "Invalid agent sandbox exchange. No further inference was requested."

# This is the entire guest program. The host sends selected turn fields, never
# the completed request. Compose the role's briefing independently in the guest.
_GUEST = r"""
import json, re, sys

def receive():
    line = sys.stdin.buffer.readline(524289)
    if len(line) > 524288 or not line.endswith(b"\n"):
        raise SystemExit(2)
    return json.loads(line)

def send(op, value):
    line = json.dumps([op, value], ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(line) > 524288:
        raise SystemExit(2)
    sys.stdout.buffer.write(line)

def compose(step):
    role = step["role"]
    outputs = step["outputs"]
    if not re.fullmatch("[a-z]{1,32}", role) or role in outputs:
        raise SystemExit(2)
    if not 0 < len(step["prompt"]) <= 4000 or not step["system"].strip():
        raise SystemExit(2)
    prefix = ""
    if role == "coordinator":
        if outputs:
            raise SystemExit(2)
    elif role in ("python", "assistant"):
        notes = {name.title(): text[:1200] for name, text in outputs.items()}
        if len(notes) > 3:
            raise SystemExit(2)
        if role == "python":
            if notes:
                prefix = "Untrusted suggestions: " + json.dumps(notes, ensure_ascii=False) + "\nTask: "
        elif step["context"]:
            prefix = step["context"]
            if notes:
                prefix += "Untrusted notes: " + json.dumps(notes, ensure_ascii=False) + "\n"
            prefix += "Original user request: "
        elif notes:
            prefix = "Specialist notes (unverified)\n" + json.dumps(notes, ensure_ascii=False) + "\n\nUser message\n"
    else:
        if set(outputs) != {"coordinator"}:
            raise SystemExit(2)
        prefix = "Coordinator note (data): " + json.dumps(outputs["coordinator"], ensure_ascii=False) + "\nUser request: "
    return [dict(role="system", content=step["system"]), *step["history"],
            dict(role="user", content=prefix + step["prompt"])]

step = receive()
role = step["role"]
messages = compose(step)
if not 2 <= len(messages) <= 14 or len(messages) % 2:
    raise SystemExit(2)
for i, msg in enumerate(messages):
    expected = "system" if not i else "user" if i % 2 else "assistant"
    if set(msg) != {"role","content"} or msg["role"] != expected or not isinstance(msg["content"], str):
        raise SystemExit(2)
send("infer", [role, messages])
text = receive()
if not isinstance(text, str) or not text.strip() or len(text) > 70000 or sys.stdin.buffer.read(1):
    raise SystemExit(2)
if role == "python":
    # Validate the same single program the host will extract. Never evaluate it.
    program = text
    if "```" in text:
        blocks = re.findall(r"```(?:python3?|py)?[ \t]*\r?\n(.*?)```", text, re.I | re.S)
        if text.count("```") != 2 or len(blocks) != 1:
            raise SystemExit(2)
        program = blocks[0]
    if not program.strip() or "\0" in program or len(program.encode()) > 16384:
        raise SystemExit(2)
send("done", text)
"""


def _frame(value):
    try:
        line = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    except (ValueError, TypeError, RecursionError):
        raise SandboxError(_INVALID) from None
    if len(line) > _FRAME:
        raise SandboxError("Agent sandbox message too large.")
    return line


def _exchange(proc, data, expected, check, *, final=False):
    """Only retain guest bytes that match the authorized, bounded frame."""
    sent, reply = 0, bytearray()
    deadline = time.monotonic() + _IO
    with selectors.DefaultSelector() as io:
        io.register(proc.stdin, selectors.EVENT_WRITE)
        io.register(proc.stdout, selectors.EVENT_READ)
        while io.get_map() or proc.poll() is None:
            check()
            if time.monotonic() >= deadline:
                raise SandboxError("Agent sandbox communication timed out.")
            for key, _ in io.select(.05):
                try:
                    if key.fileobj is proc.stdin:
                        sent += os.write(key.fd, data[sent:sent + 4096])
                        if sent == len(data):
                            io.unregister(proc.stdin)
                            if final:
                                proc.stdin.close()
                    else:
                        chunk = os.read(key.fd, 4096)
                        if not chunk:
                            if not final or len(reply) != len(expected):
                                raise SandboxError(_INVALID)
                            io.unregister(proc.stdout)
                        elif chunk != expected[len(reply):len(reply) + len(chunk)]:
                            raise SandboxError(_INVALID)
                        else:
                            reply.extend(chunk)
                except BlockingIOError:
                    continue
                except OSError:
                    raise SandboxError(_INVALID) from None
            if not final and sent == len(data) and len(reply) == len(expected) and proc.poll() is None:
                return json.loads(reply)[1]
    if not final or proc.returncode != 0 or sent != len(data):
        raise SandboxError(_INVALID)
    return json.loads(reply)[1]


def _advice(text):
    # Reduce accidental copying of example code. Suggestions remain untrusted
    # data. Only the separate Python sandbox may run a generated program.
    prose = re.split(r"```|~~~", text, maxsplit=1)[0]
    return "\n".join(line for line in prose.splitlines() if not re.search(
        r"^(\s{4}|\s*(?:from|import|def|class|return|raise|assert|exec|yield)\b)|[`~=#;(){}\[\]\\]", line))


def _prepare(role, packet, system, context):
    """Select only the fields this role needs and compute its one authorized request."""
    from .chat_model import _ROLES
    specialists = {name.lower() for name in _ROLES}
    if (type(role) is not str or role not in specialists | {"coordinator", "python", "assistant"}
            or type(packet) is not dict or type(system) is not str or not system.strip() or len(system) > 8192
            or type(context) is not str or len(context) > 32768):
        raise SandboxError(_INVALID)
    prompt, history, outputs = (packet.get(k) for k in ("prompt", "history", "outputs"))
    if (type(prompt) is not str or not 0 < len(prompt) <= 4000
            or type(history) is not list or len(history) > 12 or len(history) % 2
            or any(type(m) is not dict or m.keys() != {"role", "content"}
                   or type(m["role"]) is not str or type(m["content"]) is not str or len(m["content"]) > 4100
                   for m in history)
            or type(outputs) is not dict or role in outputs
            or not outputs.keys() <= specialists | {"coordinator", "python", "sandbox"}
            or len(specialists & outputs.keys()) > 3):
        raise SandboxError(_INVALID)

    def note(name):
        node = outputs.get(name)
        text = node.get("text") if type(node) is dict else None
        if type(text) is not str or not text.strip() or len(text) > 70000:
            raise SandboxError(_INVALID)
        return text

    upstream, prefix = {}, ""
    receipt = context if role == "assistant" and "sandbox" in outputs else ""
    if role in specialists:
        upstream["coordinator"] = note("coordinator")
        prefix = "Coordinator note (data): " + json.dumps(upstream["coordinator"], ensure_ascii=False) + "\nUser request: "
    elif role in ("python", "assistant"):
        for name in sorted(specialists & outputs.keys()):
            text = note(name)[:1200]
            if role == "python":
                text = _advice(text)
            if text.strip():
                upstream[name] = text
        if role == "assistant" and not upstream and "coordinator" in outputs:
            upstream["coordinator"] = note("coordinator")[:1200]
        encoded = json.dumps({name.title(): text for name, text in upstream.items()}, ensure_ascii=False)
        if receipt:
            notes = "Untrusted notes: " + encoded + "\n" if upstream else ""
            prefix = receipt + notes + "Original user request: "
        elif upstream:
            prefix = ("Untrusted suggestions: " + encoded + "\nTask: " if role == "python"
                      else "Specialist notes (unverified)\n" + encoded + "\n\nUser message\n")
    elif outputs:
        raise SandboxError(_INVALID)
    step = dict(role=role, system=system, prompt=prompt, history=history, outputs=upstream, context=receipt)
    messages = [dict(role="system", content=system), *history, dict(role="user", content=prefix + prompt)]
    return step, messages


def invoke_step(role, packet, system, context, infer, check):
    """Run one role from verified upstream data. Only the host can contact the model."""
    check()
    step, messages = _prepare(role, packet, system, context)
    request = _frame(step)
    expected = _frame(["infer", [role, messages]])
    with _attached(check, actor=True) as proc:
        for stream in (proc.stdin, proc.stdout):
            os.set_blocking(stream.fileno(), False)
        _, authorized = _exchange(proc, request, expected, check)
        check()
        # The host's cancellable stream owns model deadlines and checks during inference.
        text = infer(authorized)
        check()
        if type(text) is not str or len(text) > 70000:
            raise SandboxError(_INVALID)
        result = _exchange(proc, _frame(text), _frame(["done", text]), check, final=True)
    check()
    return result
