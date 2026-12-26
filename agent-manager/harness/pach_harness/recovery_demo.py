"""Exercise a retained local dispatch volume with two synthetic tenants."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

from .broker_step import TASK, _verify, execute
from .dispatch_demo import certificates, expect_denial, save
from .dispatch_pach import DispatchClient, RegistrationPach, TENANT
from .dispatch_review import project_state
from .live_pach import PachError, _encode, _id, _json, _require, _sha
from .live_shell import LiveOpenShell
from .pilot import IMAGE


def _identities(directory, project):
    # Same CA and project name, different tenant. Also test same tenant, different project.
    principals = {
        "manager": (TENANT, project, "manager"),
        "worker": (TENANT, project, "worker"),
        "observer": (TENANT, project, "observer"),
        "reviewer": (TENANT, project, "observer"),
        "peer": ("peer", project, "manager"),
        "peer-worker": ("peer", project, "worker"),
        "other-project": (TENANT, project + "-b", "manager"),
        "unlisted": (TENANT, project, "manager"),
    }
    pins = certificates(directory, project, principals=principals)
    policy = dict(schema=1, principals=[
        dict(tenant=tenant, project=scope, role=role, sha256=pins[name])
        for name, (tenant, scope, role) in principals.items() if name != "unlisted"])
    clients = {name: DispatchClient(directory / name) for name in principals}
    return pins, policy, clients


def _boundary(clients, binding, claim):
    # A physical PFS input may be bound once. The peer has its own synthetic
    # input while colliding on project, dispatch and attempt. It never releases.
    packet = {k: binding[k] for k in ("schema", "project", "dispatch_id", "attempt_id")}
    packet.update(tenant="peer", task_sha256=_sha(TASK))
    peer = dict(binding, tenant="peer", input_commit=secrets.token_hex(16),
                packet_sha256=_sha(_encode(packet)))
    observer = clients["observer"]
    manager = clients["manager"]
    _require(clients["peer"]("bind", peer) == {"state": "bound"}, "Peer binding failed")
    receipt = clients["peer-worker"]("register", peer)
    _require(clients["peer"]("inspect", peer)["receipt"] == receipt
             and receipt["reservation_id"] != claim["reservation_id"], "Colliding reservations")
    _require(observer("inspect", binding) == manager("inspect", binding), "Observer read failed")
    for name, op, body in [
        ("manager", "inspect", peer), ("worker", "register", peer),
        ("peer", "inspect", binding), ("peer-worker", "register", binding),
        ("peer", "claim", claim), ("other-project", "inspect", binding),
        ("unlisted", "inspect", binding), ("worker", "claim", claim),
        ("manager", "register", binding), ("observer", "claim", claim),
    ]:
        expect_denial(clients[name], op, body, 403)
    _require(manager("inspect", binding)["claims"] == 0, "Denied requests consumed a claim")


def _revoke(cluster, policy, clients, binding, revoked_pin, *, timeout=120):
    # ConfigMap projections are asynchronous. Only an actual 403 counts as a denial.
    cluster.update_policy(dict(schema=1, principals=[
        p for p in policy["principals"] if p["sha256"] != revoked_pin]))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            clients["observer"]("inspect", binding)
        except PachError as exc:
            if str(exc) != "inspect rejected (403)":
                raise
            clients["manager"]("inspect", binding)
            return
        time.sleep(1)
    raise PachError("Observer revocation unconfirmed")


def _read(case, name):
    path = case / name
    _require(not path.is_symlink() and path.is_file(), "Missing recovery material")
    with path.open("rb") as stream:
        raw = stream.read(16385)
    _require(len(raw) <= 16384, "Oversized recovery record")
    value = _json(raw)
    _require(isinstance(value, dict) and raw == _encode(value), "Invalid recovery record")
    return value


def _durable(case, name, value):
    # save uses exclusive creation and fsync on the file. Persist the directory entry too.
    save(case / name, value)
    directory = os.open(case, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _case(case, *, allow_intent=False):
    _require(not case.is_symlink() and case.is_dir() and case.stat().st_uid == os.getuid()
             and case.stat().st_mode & 0o077 == 0, "Expected a private case directory")
    volume = _read(case, "volume.json")
    _require(set(volume) == {"project", "ledger_id", "pvc_uid"} and volume["project"] == case.name,
             "Wrong recovery project")
    _id(volume["ledger_id"])
    _require(isinstance(volume["pvc_uid"], str) and re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", volume["pvc_uid"]), "Invalid PVC UID")
    record = _read(case, "binding.json")
    if allow_intent and not os.path.lexists(case / "release.json"):
        from .broker_step import _verify_native
        proof = _read(case, "intent.json")
        binding, _ = _verify_native(record.get("binding"), proof)
    else:
        proof = _read(case, "release.json")
        binding, _, _ = _verify(record.get("binding"), proof)
    packet = {k: binding[k] for k in ("schema", "project", "tenant", "attempt_id", "dispatch_id")}
    packet["task_sha256"] = _sha(TASK)
    _require(proof["project"] == case.name and
             _encode(record) == _encode(dict(binding=binding, packet=packet)), "Wrong packet")
    return volume, binding, proof


def _claim(binding, proof):
    return dict(binding=binding, reservation_id=proof["output"]["reservation_id"],
                delivery_id=proof["delivery_id"])


def _lost_reply(journal, manager, binding, proof):
    """Discard the first completion response after the server commits it."""
    class Dropped(Exception):
        pass

    def interrupt(action, body):
        reply = manager(action, body)
        if action == "complete":
            raise Dropped
        return reply

    try:
        journal.reconcile(interrupt, binding, proof)
    except Dropped:
        return
    raise PachError("Completion response loss was not exercised")


def _completed(clients, binding, proof, execution):
    manager = clients["manager"]
    claim = _claim(binding, proof)
    state = manager("inspect", binding)
    _require(state["state"] == "completed" and state["receipt"] == proof["output"]
             and all(state[key] == 1 for key in ("reservations", "deliveries", "claims"))
             and _encode(state["execution"]) == _encode(execution), "Expected one exact completion")
    _require(manager("claim", claim) == dict(delivery_id=claim["delivery_id"], claimed=False),
             "Redelivered a completed dispatch")
    expect_denial(clients["peer"], "inspect", binding, 403)
    expect_denial(clients["worker"], "complete", dict(claim, execution=execution), 403)
    expect_denial(clients["peer"], "complete", dict(claim, execution=execution), 403)
    return state


def _sandbox(root, attempt_id=None):
    shell = LiveOpenShell(cli=str(root / "os10/bin/openshell"), home=str(root / "home"),
                          gateway="pam-vm", driver="vm", image=IMAGE, attempt_id=attempt_id)
    shell.probe()
    return shell


def _resume_release(case, manager, binding, proof, journal, credentials=None):
    """An explicit one-time resume for a proven release, never for a consumed claim."""
    _require(not os.path.lexists(case / "execution.json"), "Existing execution. Use --restore.")
    root = case.parent
    pach = RegistrationPach(project=case.name, manager=manager, pachctl=root / "bin/pachctl",
                            credentials=credentials)
    pach.probe()
    packet = _read(case, "binding.json")["packet"]
    if "delivery_id" in proof:
        verified = pach.recover_release(binding, packet, proof)
        _require(_encode(verified) == _encode(proof), "Release did not match the stored job")
    else:
        verified = pach.recover_release(binding, packet, proof, unconfirmed=True)
        _verify(binding, verified)
        _require(_encode(verified) == _encode(dict(proof, delivery_id=verified["delivery_id"])),
                 "Recovered release did not match the original intent")
        _durable(case, "release.json", verified)
    # A concurrent claim between inspection and execute still loses at the SQL claim gate.
    execution = execute(manager, _sandbox(root, binding["attempt_id"]), binding, verified)
    journal.record(binding, verified, execution)
    return verified


def _restore(cluster, cleanup, directory, pins, policy, clients, case, material, resume,
             credentials=None):
    """Fresh host, new client keys. Never issue a claim for an uncertain dispatch."""
    from .completion_journal import CompletionJournal
    volume, binding, proof = material
    # No worker, peer or revoked observer grant in the new policy.
    limited = dict(schema=1, principals=[p for p in policy["principals"]
                                        if p["sha256"] == pins["manager"]])
    cluster.restore(cleanup, directory, pins, ledger_id=volume["ledger_id"],
                    policy=limited, pvc_uid=volume["pvc_uid"])
    with cluster.forward():
        manager = clients["manager"]
        journal = CompletionJournal(case)
        if resume:
            proof = _resume_release(case, manager, binding, proof, journal, credentials)
        state = journal.reconcile(manager, binding, proof)
        _require(state["state"] == "completed", "Incomplete recovery. Hold for operator review.")
        expect_denial(clients["observer"], "inspect", binding, 403)
        expect_denial(clients["worker"], "register", binding, 403)
        _require(manager("inspect", binding) == state, "Recovered state changed")
        # Never overwrite the first independently recovered state. A subsequent
        # process must see the exact same ledger receipt, including sandbox ID.
        report = case / "readback.json"
        if not os.path.lexists(report):
            save(report, state)
        _require(_encode(_read(case, report.name)) == _encode(state), "Readback mismatch")
        print("Recovered the recorded completion with fresh credentials", flush=True)


def _drop_release(pach, case):
    """Lose the release response before the host learns its delivery ID."""
    class Dropped(Exception):
        pass

    manager = pach.manager

    def interrupt(action, body):
        reply = manager(action, body)
        if action == "release":
            raise Dropped
        return reply

    pach.manager = interrupt
    try:
        pach.verify_and_release(before_release=lambda intent: _durable(case, "intent.json", intent))
    except Dropped:
        return
    finally:
        pach.manager = manager
    raise PachError("Release response loss was not exercised")


def _exercise(root, cluster, cleanup, directory, pins, policy, clients, case, stop_after_release,
              credentials=None):
    from .completion_journal import CompletionJournal
    if not stop_after_release:
        _sandbox(root)  # Verify the gateway before creating a project pipeline.
    manager = clients["manager"]
    pach = RegistrationPach(project=case.name, manager=manager, pachctl=root / "bin/pachctl",
                            credentials=credentials)
    pach.probe()
    ledger_id = secrets.token_hex(16)
    first = cluster.install(cleanup, directory, pins, ledger_id=ledger_id, policy=policy)
    _durable(case, "volume.json", dict(ledger_id=ledger_id, pvc_uid=cluster.pvc_uid, project=case.name))
    print("Volume bound", flush=True)
    with cluster.forward():
        pach.provision(existing_project=credentials is not None)
        if credentials is None:
            cleanup.callback(pach._cmd, "stop", "pipeline", "review-notes")
        pach.submit(TASK, lambda binding, packet: _durable(
            case, "binding.json", dict(binding=binding, packet=packet)))
        binding = pach.dispatch
        if stop_after_release:
            _drop_release(pach, case)
            print("Stopped after losing the release reply. Resume explicitly.", flush=True)
            return
        proof = pach.verify_and_release(before_release=lambda intent: _durable(case, "intent.json", intent))
        _durable(case, "release.json", proof)
        claim = _claim(binding, proof)
        _boundary(clients, binding, claim)
        _revoke(cluster, policy, clients, binding, pins["observer"])
        print("PPS release verified, cross-tenant calls and revoked observer denied", flush=True)
    second = cluster.restart(cleanup)
    _require(first != second, "Pod did not change")
    with cluster.forward():
        expect_denial(clients["observer"], "inspect", binding, 403)
        _require(pach.verify_and_release() == proof, "Release changed after restart")
        _require(clients["worker"]("register", binding) == proof["output"], "Reservation changed")
        _require(manager("inspect", binding)["claims"] == 0, "Unexpected claim")
        shell = _sandbox(root, binding["attempt_id"])
        execution = execute(manager, shell, binding, proof)
        status = shell.status()
        _require(status["cleanup"] == "confirmed" and status["outcome"] == "succeeded"
                 and status["sandbox_id"] == execution["sandbox_id"], "Unconfirmed sandbox record")
        journal = CompletionJournal(case)
        journal.record(binding, proof, execution)
        print("Recorded disposed sandbox result before completion", flush=True)
    third = cluster.restart(cleanup)
    _require(len({first, second, third}) == 3, "Missing independent replacement")
    with cluster.forward():
        pending = project_state(clients["reviewer"], binding)
        _require(pending["state"] == "claimed" and pending["guidance"] == "hold",
                 "Reviewer did not hold uncertain work")
        _require(manager("claim", claim) == dict(delivery_id=proof["delivery_id"], claimed=False),
                 "Repeated a consumed claim")
        _lost_reply(journal, manager, binding, proof)
        journal.reconcile(manager, binding, proof)
        body = dict(claim, execution=execution)
        _require(manager("complete", body) == dict(state="completed", delivery_id=proof["delivery_id"]),
                 "Duplicate completion changed outcome")
        expect_denial(manager, "complete", dict(claim, execution=dict(execution, sandbox_id="other")), 409)
        state = _completed(clients, binding, proof, execution)
        review = project_state(clients["reviewer"], binding)
        _require(review["state"] == "completed" and review["sandbox_deleted"] is True,
                 "Missing reviewer completion")
        save(case / "verified.json", dict(pods=[first, second, third], state=state,
                                          pending=pending, review=review))
    print("Two replacements, one claim and one immutable result", flush=True)


def run(root, restore=None, *, resume=False, stop_after_release=False, native=False):
    from .dispatch_volume import PersistentCluster
    _require(root.is_dir() and root.stat().st_uid == os.getuid()
             and root.stat().st_mode & 0o077 == 0, "Expected private runtime directory")
    _require((not resume or restore is not None) and (not stop_after_release or restore is None),
             "Invalid recovery mode")
    _require(native is (restore is None or resume), "Use --native for new or resumed work only")
    project = "pam-d-" + secrets.token_hex(5) if restore is None else restore
    _require(re.fullmatch(r"pam-d-[a-f0-9]{10}", project), "Invalid recovery project")
    case = root / project
    material = _case(case, allow_intent=resume) if restore is not None else None
    if resume:
        _require(not os.path.lexists(case / "execution.json"), "Existing execution. Use --restore.")
    cluster = PersistentCluster(root, project)
    if material is None:
        case.mkdir(mode=0o700)
    print("Synthetic project", project, flush=True)
    with tempfile.TemporaryDirectory(dir=case) as temp, ExitStack() as cleanup:
        directory = Path(temp)
        pins, policy, clients = _identities(directory, project)
        credentials = None
        if native:
            from .native_dispatch import session
            _require(resume or material is None, "Completion readback requires no Pachyderm session")
            credentials = cleanup.enter_context(session(root, project, provision=material is None))
        if material is None:
            _exercise(root, cluster, cleanup, directory, pins, policy, clients, case,
                      stop_after_release, credentials)
        else:
            _restore(cluster, cleanup, directory, pins, policy, clients, case, material, resume, credentials)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--synthetic-only", action="store_true", required=True,
                        help="Use only synthetic pilot data")
    parser.add_argument("--native", action="store_true",
                        help="Use an operator-provisioned short-lived project robot")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore", metavar="PROJECT", help="Reconcile recorded work without execution")
    mode.add_argument("--resume-released", metavar="PROJECT",
                      help="Reverify native evidence and execute a still-unclaimed synthetic release")
    mode.add_argument("--stop-after-release", action="store_true",
                      help="Drop the release response and stop before claiming the job")
    options = parser.parse_args()
    os.umask(0o077)
    resume = options.resume_released is not None
    run(options.runtime.resolve(strict=True), options.resume_released if resume else options.restore,
        resume=resume, stop_after_release=options.stop_after_release, native=options.native)
