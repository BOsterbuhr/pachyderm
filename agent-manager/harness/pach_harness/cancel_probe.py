"""One synthetic cancellation and orphan cleanup on the dedicated pilot microVM."""

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import stat
import sys

from .dispatch_pach import PYTHON_IMAGE
from .live_shell import LiveOpenShell, LiveShellCancelled, LiveShellError


_TARGET = dict(gateway="pam-vm", endpoint="https://127.0.0.1:17671", version="0.1.10",
               driver="vm", workspace="default")
_TASK = 'import time\ntime.sleep(10)\nprint("null")\n'


class _ProbeError(LiveShellError):
    """Fixed diagnostic messages suitable for the operator."""


def _require(ok, message):
    if not ok:
        raise _ProbeError(message)


def _options(runtime, attempt_id):
    root = Path(runtime)
    _require(root.is_absolute(), "absolute runtime required")
    root = root.resolve(strict=True)
    _require(root not in (Path("/"), Path.home().resolve()), "dedicated runtime required")
    for directory in (root, root / "home", root / "os10", root / "os10/bin"):
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                 and not meta.st_mode & 0o022, "unsafe runtime directory")
        if directory in (root, root / "home"):
            _require(stat.S_IMODE(meta.st_mode) == 0o700, "private runtime required")
    cli = root / "os10/bin/openshell"
    meta = cli.lstat()
    _require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
             and not meta.st_mode & 0o022, "unsafe OpenShell CLI")
    return dict(cli=cli, home=root / "home", gateway="pam-vm", driver="vm",
                image=PYTHON_IMAGE, attempt_id=attempt_id)


class _Pilot(LiveOpenShell):
    def _json(self, *args, **kwargs):
        data = super()._json(*args, **kwargs)
        if args == ("gateway", "list"):
            # Pin the local registration before the subsequent gateway info RPC.
            _require(isinstance(data, list), "unexpected gateway list")
            endpoints = [p.get("endpoint") for p in data
                         if isinstance(p, dict) and p.get("name") == "pam-vm"]
            _require(endpoints == [_TARGET["endpoint"]], "unexpected microVM registration")
        return data

    def probe(self):
        target = super().probe()
        _require(target == _TARGET, "unexpected microVM gateway")
        return target

    def present(self, sandbox_id):
        """Use the broker's complete inventory and ownership checks even after cleanup."""
        state = self._journal().update()
        _require(state["gateway"] == self.probe() and state["sandbox_id"] == sandbox_id
                 and sandbox_id, "changed sandbox scope")
        return self._find(state["sandbox"], state["nonce"], sandbox_id) == sandbox_id


class _Orphaned(Exception):
    """Injected only after the real cancellation interrupted the local exec client."""


class _Owner(_Pilot):
    """Child process. Leave exactly one cancelled allocation for the parent."""

    interrupted = False

    def _call(self, *args, **kwargs):
        if args[:2] != ("sandbox", "exec"):
            return super()._call(*args, **kwargs)
        # Creation, identity, policy, revision and providers have been verified.
        self.ready.send_bytes(self.status()["sandbox_id"].encode("ascii"))
        try:
            return super()._call(*args, **kwargs)
        except LiveShellCancelled:
            self.interrupted = True
            raise

    def _dispose(self, name, nonce, sandbox_id):
        if self.interrupted and self.status()["cancel_requested"]:
            raise _Orphaned
        return super()._dispose(name, nonce, sandbox_id)


def _worker(options, ready):
    with ready:
        try:
            owner = _Owner(**options)
            owner.ready = ready
            owner.run(source=_TASK)
        except _Orphaned:
            return
        except Exception:
            pass  # Keep private CLI diagnostics and paths out of the report.
    raise SystemExit(1)


class _Replay(_Pilot):
    def _launch(self, *args, **kwargs):
        # Even a regression in the reservation check cannot submit a second VM.
        raise LiveShellError("replay crossed the local launch fence")


def _check_replay(options):
    try:
        _Replay(**options).run(source=_TASK)
    except LiveShellError as error:
        if str(error) == "attempt already reserved, do not resubmit":
            return
        raise
    raise LiveShellError("replayed attempt")


def _cancel_and_recover(options, worker, ready):
    control = _Pilot(**options)
    sandbox_id = None
    try:
        _require(ready.poll(240), "allocation timed out")
        sandbox_id = ready.recv_bytes(128).decode("ascii")
        before = control.status()
        _require(before["phase"] == "executing" and before["sandbox_id"] == sandbox_id
                 and control.present(sandbox_id), "no matching live allocation")
        requested = control.cancel()
        _require(requested["phase"] == "executing" and requested["cancel_requested"] is True,
                 "cancellation missed the execution window")
        worker.join(60)
        _require(worker.exitcode == 0, "owner did not defer disposal")
        recovery = _Pilot(**options)
        orphan = recovery.status()
        _require(orphan["phase"] == "cancelled" and orphan["cleanup"] == "unknown"
                 and orphan["outcome"] == "unknown" and recovery.present(sandbox_id),
                 "orphan not independently observed")
    finally:
        # Never signal a process group or race an active owner's cleanup. Only
        # reconcile an ID received from this child's private pipe. Never adopt.
        if worker.is_alive():
            worker.join(270)
        _require(not worker.is_alive(), "owner still active")
        if sandbox_id:
            recovery = _Pilot(**options)
            _require(recovery.status()["sandbox_id"] == sandbox_id, "changed recovery ID")
            final = recovery.reconcile()
    _require(final == dict(orphan, cleanup="confirmed") and not recovery.present(sandbox_id),
             "disposal not confirmed")
    _check_replay(options)
    _require(_Pilot(**options).status() == final, "attempt changed after replay challenge")
    return dict(schema=1, synthetic=True, gateway="pam-vm", driver="vm", version=_TARGET["version"],
                phase_at_cancel=before["phase"], orphan_observed=True, active_after=False,
                replay_blocked=True, **final)


def run(runtime):
    attempt_id = secrets.token_hex(16)
    options = _options(runtime, attempt_id)
    _Pilot(**options).probe()
    print(f"Cancellation drill attempt {attempt_id}", file=sys.stderr, flush=True)
    context = multiprocessing.get_context("spawn")
    ready, child = context.Pipe(duplex=False)
    with ready, child:
        worker = context.Process(target=_worker, args=(options, child))
        worker.start()
        child.close()
        try:
            return _cancel_and_recover(options, worker, ready)
        finally:
            if not worker.is_alive():
                worker.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--synthetic-only", required=True, action="store_true")
    args = parser.parse_args(argv)
    try:
        report = run(args.runtime)
    except (EOFError, OSError, ValueError, RuntimeError) as exc:
        diagnostic = str(exc) if isinstance(exc, _ProbeError) else "unverified broker response"
        print(f"Cancellation drill incomplete ({diagnostic}). Preserve the attempt and investigate.",
              file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
