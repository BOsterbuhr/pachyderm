"""Trusted host only. Bind one authorized evidence handle to one native PPS job."""
from contextlib import ExitStack, contextmanager
from copy import copy
import fcntl
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from .live_pach import (LivePach, PachError, RobotCredentials, _MAX_REPORT, _PIPELINE,
                        _REPORT, _TASK, _TASKS, _encode, _evidence_repo, _id, _json, _sha)
from .pilot import TRANSFORM


class HandleJobError(PachError):
    """The manager must hold this job. Never replace an uncertain publication."""


def _check(ok, reason="job_binding_mismatch"):
    if not ok:
        raise HandleJobError(reason)


def _source(resolve, handle_id, project):
    """The parent resolver must freshly authorize and read the exact native commit."""
    row, raw = resolve(_id(handle_id))
    _check(type(row) is dict and "content" not in row and type(raw) is bytes
           and type(row["size"]) is int and 0 < len(raw) == row["size"] <= _MAX_REPORT
           and row["sha256"] == _sha(raw) and row["handle_id"] == handle_id
           and row["state"] == "verified" and row["tenant"] == "synthetic"
           and row["project"] == project and row["actor"] == "a1"
           and row["repo"] == _evidence_repo(row["owner"]) and row["path"] == _REPORT,
           "handle_mismatch")
    text = raw.decode()
    # Project only allowlisted metadata. Report text, session data and extra
    # fields supplied by a resolver must never enter either the task or log.
    return dict(tenant=row["tenant"], project=project, actor=row["actor"], owner=row["owner"],
                run_id=_id(row["run_id"]), handle_id=handle_id, repo=row["repo"], path=_REPORT,
                source_commit=_id(row["commit"]), source_sha256=row["sha256"], size=len(raw),
                lines=len(text.splitlines()), words=len(text.split()))


@contextmanager
def _locked(path, create):
    """O_EXCL is the sole publication gate. A restart cannot create or truncate."""
    parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        folder = os.fstat(parent)
        _check(folder.st_uid == os.geteuid() and not folder.st_mode & 0o077)
        flags = os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(path.name, flags, 0o600, dir_fd=parent)
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            info = os.fstat(fd)
            _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                   and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def append(record):
                raw = _encode(record) + b"\n"
                _check(stream.write(raw) == len(raw), "job_binding_unknown")
                os.fsync(fd)

            raw = stream.read(8193)
            _check(len(raw) <= 8192 and (not raw or raw.endswith(b"\n")))
            records = [_json(line) for line in raw.splitlines()]
            _check(raw == b"".join(_encode(row) + b"\n" for row in records))
            if create:
                _check(not records)
                os.fsync(parent)
            else:
                _check(len(records) in (2, 3), "publication_unknown")
            yield records, append
    finally:
        os.close(parent)


def _publish(client, packet, spec, binding, append):
    # Starting a commit already propagates a downstream job. Persist its ID
    # before uploading, even when the eventual publish reply will be lost.
    recorded = None

    def opened(project, revision, repo, commit, size, digest):
        nonlocal recorded
        _check(recorded is None and (project, revision, repo) == (client.project, spec, _TASKS)
               and (size, digest) == binding, "publication_unknown")
        recorded = _id(commit)
        append(dict(commit=recorded, size=size, sha256=digest))

    _check(client.before_upload is None)
    client.before_upload = opened
    try:
        commit = client.publish(packet)
        _check(recorded is not None and recorded == commit, "publication_unknown")
        return recorded
    finally:
        client.before_upload = None


def _verify(client, packet, spec, commit, binding):
    # Keep rehydrated state off the caller's client. In particular a fresh
    # recovery client must not acquire the ability to publish a second task.
    reader = copy(client)
    reader._spec_id = spec
    reader._bindings = {(_TASKS, commit): binding}
    _, raw = reader._read(_TASKS, commit, _TASK, binding)
    expected = dict(project=client.project, repo=_TASKS, commit=commit, input_path=_TASK,
                    pipeline=_PIPELINE, pipeline_version=1, image=TRANSFORM,
                    data_total=1, data_processed=1, spec_commit=spec, job=commit,
                    output_commit=commit, output_path=_TASK, sha256=binding[1])
    _check(raw == _encode(packet)
           and _encode(reader.wait(commit)) == _encode(dict(expected, output=packet))
           and reader._revision(allow_stopped=True) == spec, "missing_or_mismatched_result")
    return dict(expected, handle_id=packet["handle_id"], source_commit=packet["source_commit"],
                source_sha256=packet["source_sha256"])


def run(path, *, client, resolve, handle_id, create=False):
    """Publish once on explicit creation. Otherwise re-read the pinned job only."""
    failure = "job_binding_mismatch"
    try:
        _check(type(create) is bool and type(client) is LivePach and client.image == TRANSFORM
               and type(client._credentials) is RobotCredentials
               and re.fullmatch("pam-tree-[a-f0-9]{10}", client.project)
               and client.project == client._credentials.project)
        failure = "handle_unavailable"
        source = _source(resolve, handle_id, client.project)
        with client._lock, ExitStack() as locks:
            if create:
                # A failed read-only preflight must not consume the path.
                # LivePach.publish repeats the revision check under both locks.
                failure = "pipeline_unavailable"
                spec = client._revision()
                _check(client._spec_id == spec and client.before_upload is None
                       and _TASKS not in client._blocked)
            failure = "job_binding_unavailable"
            records, append = locks.enter_context(_locked(Path(path), create))
            if not create:
                failure = "pipeline_unavailable"
                spec = client._revision(allow_stopped=True)
                _check(client._spec_id in (None, spec))
            failure = "job_binding_mismatch"
            packet = dict(schema=1, task_id=uuid4().hex if create else _id(records[0]["packet"]["task_id"]),
                          **source)
            raw = _encode(packet)
            binding = len(raw), _sha(raw)
            intent = dict(packet=packet, deployment=client._credentials.deployment_id,
                          writer=client._credentials.principal, spec_commit=spec,
                          spec_sha256=_sha(_encode(client._spec)))
            if create:
                failure = "publication_unknown"
                append(intent)
                commit = _publish(client, packet, spec, binding, append)
            else:
                _check(_encode(records[0]) == _encode(intent))
                commit = _id(records[1]["commit"])
                task = dict(commit=commit, size=binding[0], sha256=binding[1])
                _check(_encode(records[1]) == _encode(task))
            failure = "missing_or_mismatched_result"
            receipt = _verify(client, packet, spec, commit, binding)
            if len(records) == 3:
                _check(_encode(records[2]) == _encode(receipt), failure)
            else:
                failure = "job_binding_unknown"
                append(receipt)
            return receipt
    except HandleJobError:
        raise
    except Exception:
        # Native errors and resolver failures can carry sensitive context.
        raise HandleJobError(failure) from None
