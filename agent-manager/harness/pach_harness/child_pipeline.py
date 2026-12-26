"""Live M04 recovery exercise. Run only on the prepared local pilot."""
from functools import partial
import multiprocessing
import os

from . import child_probe, coexist, handle_job
from .live_pach import PachError, _encode, _sha
from .pach_auth import Blocked, _require


def _hold(function, expected):
    try:
        function()
    except handle_job.HandleJobError as exc:
        _require(str(exc) == expected, "unexpected_job_error")
        return
    raise Blocked("expected_job_hold_missing")


def _resume(pipe, directory, admission_pin, cli, parent, publisher, handle, file_reader=False):
    """New trusted manager process with two temporary scoped credentials.

    Receive credentials through spawn IPC only. No administrator, model,
    original client bindings or original return value in the new process.
    """
    os.umask(0o077)
    try:
        options = child_probe._restore(directory, admission_pin, parent, file_reader=file_reader)
        client = child_probe._client(cli, publisher)
        if file_reader:
            child_probe._check_publisher(client, pipeline=True)
        resolver = partial(child_probe.resolve, directory, options, cli, parent,
                           file_reader=file_reader, pipeline=True)
        result = handle_job.run(directory / "job.jsonl", client=client, resolve=resolver, handle_id=handle)
        pipe.send(result)
    except Exception:
        pipe.send(None)
    finally:
        pipe.close()


def _fresh_manager(*args):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    with receiver, sender:
        process = context.Process(target=_resume, args=(sender, *args))
        process.start()
        sender.close()
        try:
            process.join(timeout=240)
            _require(process.exitcode == 0 and receiver.poll(), "restart_unconfirmed")
            result = receiver.recv()
            _require(isinstance(result, dict), "recovery_denied")
            return result
        finally:
            # The recovery client is read-only with respect to PFS and PPS.
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
                if process.is_alive():
                    process.kill()
                    process.join()
            process.close()


def _exercise(directory, options, cli, parent, publisher, writer, rows, *, file_reader=False):
    source = rows["a4"]
    handle = source["handle_id"]
    path = directory / "job.jsonl"
    resolver = partial(child_probe.resolve, directory, options, cli, parent,
                       file_reader=file_reader, pipeline=True)
    original = writer.publish
    published = []

    def drop_reply(packet):
        _require(not published, "repeated_publication")
        published.append(original(packet))
        raise PachError("Synthetic lost publication reply")

    # Only this instance discards the successful response. No job, file or
    # external service is changed to induce the fault.
    writer.publish = drop_reply
    try:
        _hold(partial(handle_job.run, path, client=writer, resolve=resolver,
                      handle_id=handle, create=True), "publication_unknown")
    finally:
        writer.publish = original
    _require(len(published) == 1, "publish_reply_not_dropped")
    pin = _sha(_encode(child_probe._manifest(options, file_reader=file_reader)))
    receipt = _fresh_manager(directory, pin, cli, parent, publisher, handle, file_reader)
    _require(receipt["job"] == receipt["commit"] == receipt["output_commit"] == published[0]
             and receipt["source_commit"] == source["commit"] and receipt["handle_id"] == handle
             and receipt["source_sha256"] == source["sha256"] and receipt["spec_commit"] == writer._spec_id,
             "unexpected_job_receipt")
    before = path.read_bytes()
    client = child_probe._client(cli, publisher)
    retry = partial(handle_job.run, path, client=client, resolve=resolver)
    # This second handle is a real authorized report, but it did not launch
    # the original job. A substituted handle must never earn that receipt.
    _hold(partial(retry, handle_id=rows["a6"]["handle_id"]), "job_binding_mismatch")
    blocked = []
    fetch = client._cmd

    def missing(*args, **kwargs):
        data = fetch(*args, **kwargs)
        if args == ("get", "file", "review-notes@" + published[0] + ":/task.json"):
            _require(data, "output_already_missing")
            blocked.append(True)
            return b""
        return data

    client._cmd = missing
    try:
        _hold(partial(retry, handle_id=handle), "missing_or_mismatched_result")
    finally:
        client._cmd = fetch
    _require(blocked == [True] and _encode(retry(handle_id=handle)) == _encode(receipt)
             and path.read_bytes() == before, "recovery_changed_receipt")

    inventory = coexist._jobs(writer, writer._spec_id, set(published))
    summary = {k: receipt[k] for k in ("pipeline", "pipeline_version", "spec_commit", "job", "source_commit",
                                      "source_sha256", "output_commit", "sha256", "data_total", "data_processed")}
    return dict(job=summary, dropped_publication_reply=True, new_manager_process=True,
                substituted_handle_refused=True, simulated_empty_output_refused=True,
                empty_bootstrap=writer._spec_id in inventory, verified_packet_jobs=len(published))


if __name__ == "__main__":
    raise SystemExit(child_probe.main(job=_exercise))
