"""Run one credential-free agent in a fresh sandbox with a single inference callback."""
import json
import os
import selectors
import time

from .chat_sandbox import SandboxError, _attached


_WALL = 960  # Enough for the 15-minute host turn. The guest only spends CPU on framing.
_IO = 15
_FRAME = 512 * 1024
_INVALID = "Invalid agent sandbox exchange. No further inference was requested."

# This is the entire guest program. Role, messages and model output travel over
# the private pipes as JSON data, never through executable arguments or files.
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

role, messages = receive()
if not re.fullmatch("[a-z][a-z0-9-]{0,31}", role) or not 2 <= len(messages) <= 14 or len(messages) % 2:
    raise SystemExit(2)
for i, msg in enumerate(messages):
    expected = "system" if not i else "user" if i % 2 else "assistant"
    if set(msg) != {"role","content"} or msg["role"] != expected or not isinstance(msg["content"], str):
        raise SystemExit(2)
send("infer", [role, messages])
text = receive()
if not isinstance(text, str) or len(text) > 70000 or sys.stdin.buffer.read(1):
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
    """Match exactly one frame in each direction without buffering guest-controlled output."""
    sent = received = 0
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
                            if not final or received != len(expected):
                                raise SandboxError(_INVALID)
                            io.unregister(proc.stdout)
                        elif chunk != expected[received:received + len(chunk)]:
                            raise SandboxError(_INVALID)
                        else:
                            received += len(chunk)
                except BlockingIOError:
                    continue
                except OSError:
                    raise SandboxError(_INVALID) from None
            if not final and sent == len(data) and received == len(expected) and proc.poll() is None:
                return
    if not final or proc.returncode != 0:
        raise SandboxError(_INVALID)


def invoke(role, messages, infer, check):
    """Authorize the original request once. Only the host can select and contact a model."""
    from .chat_model import _ROLES
    check()
    if (type(role) is not str or role not in {"coordinator", "python", "assistant", *(r.lower() for r in _ROLES)}
            or type(messages) is not list or not 2 <= len(messages) <= 14
            or any(type(m) is not dict or m.keys() != {"role", "content"}
                   or type(m["role"]) is not str or type(m["content"]) is not str for m in messages)):
        raise SandboxError(_INVALID)
    request = _frame([role, messages])
    expected = _frame(["infer", [role, messages]])
    with _attached(check, actor=True) as proc:
        for stream in (proc.stdin, proc.stdout):
            os.set_blocking(stream.fileno(), False)
        _exchange(proc, request, expected, check)
        check()
        # The host's cancellable stream owns model deadlines and checks during inference.
        text = infer(json.loads(request)[1])
        check()
        if type(text) is not str or len(text) > 70000:
            raise SandboxError(_INVALID)
        _exchange(proc, _frame(text), _frame(["done", text]), check, final=True)
    check()
    return text
