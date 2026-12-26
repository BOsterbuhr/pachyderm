"""One synthetic native registration using a fresh, disposable PostgreSQL pod."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import tempfile

from .broker_step import TASK, execute
from .completion_journal import CompletionJournal
from .dispatch_demo import expect_denial
from .dispatch_pach import RegistrationPach, TENANT
from .dispatch_review import project_state
from .live_pach import _require
from .native_dispatch import session
from .native_pilot import _admin
from .postgres_config import driver_payload
from .recovery_demo import (_claim, _completed, _drop_release, _durable, _identities,
                            _lost_reply, _read, _sandbox)


def _exercise(root, case, clients, credentials):
    manager = clients["manager"]
    params = dict(project=case.name, manager=manager, pachctl=root / "bin/pachctl",
                  credentials=credentials)
    writer = RegistrationPach(**params)
    writer.probe()
    writer.provision(existing_project=True)
    writer.submit(TASK, lambda binding, packet: _durable(
        case, "binding.json", dict(binding=binding, packet=packet)))
    binding = writer.dispatch
    _drop_release(writer, case)
    print("Native job verified, release reply discarded", flush=True)

    reader = RegistrationPach(**params)
    reader.probe()
    proof = reader.recover_release(binding, _read(case, "binding.json")["packet"],
                                   _read(case, "intent.json"), unconfirmed=True)
    _durable(case, "release.json", proof)
    _require(clients["worker"]("register", binding) == proof["output"], "Changed reservation")
    claim = _claim(binding, proof)
    observer = clients["reviewer"]
    expect_denial(clients["worker"], "claim", claim, 403)
    expect_denial(observer, "claim", claim, 403)
    expect_denial(clients["peer"], "inspect", binding, 403)
    expect_denial(manager, "claim", dict(claim, delivery_id="0"*32), 409)
    _require(project_state(observer, binding)["state"] == "released", "Claim consumed prematurely")
    shell = _sandbox(root, binding["attempt_id"])
    execution = execute(manager, shell, binding, proof)
    journal = CompletionJournal(case)
    journal.record(binding, proof, execution)
    status = shell.status()
    _require(status["cleanup"] == "confirmed" and status["outcome"] == "succeeded"
             and status["sandbox_id"] == execution["sandbox_id"], "Incomplete sandbox cleanup")
    pending = project_state(observer, binding)
    _require(pending["guidance"] == "hold" and pending["outcome"] == "unknown",
             "Expected an unconfirmed broker result")
    _lost_reply(journal, manager, binding, proof)
    journal.reconcile(manager, binding, proof)
    state = _completed(clients, binding, proof, execution)
    review = project_state(observer, binding)
    _require(review["outcome"] == "recorded" and review["sandbox_deleted"] is True,
             "Missing observer readback")
    _durable(case, "verified.json", dict(state=state, pending=pending, review=review))
    print("One reservation, delivery and claim. Completion reconciled. VM deleted.", flush=True)


def run(root):
    from .postgres_pod import PostgresCluster
    _admin(root)
    driver_payload(root)
    _sandbox(root)
    project = "pam-d-" + secrets.token_hex(5)
    cluster = PostgresCluster(root, project)
    case = root / project
    case.mkdir(mode=0o700)
    print("Fresh synthetic project", project, flush=True)
    with tempfile.TemporaryDirectory(dir=case) as temp, ExitStack() as cleanup:
        directory = Path(temp)
        pins, policy, clients = _identities(directory, project)
        policy["principals"] = [p for p in policy["principals"]
                                if (p["tenant"], p["project"]) == (TENANT, project)]
        cluster.install(cleanup, directory, pins, ledger_id=secrets.token_hex(16), policy=policy)
        cleanup.enter_context(cluster.forward())
        print("PostgreSQL listener ready", flush=True)
        with session(root, project, provision=True) as credentials:
            _exercise(root, case, clients, credentials)
    print("Temporary service removed and pipeline stopped", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--synthetic-only", required=True, action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    run(args.runtime.resolve(strict=True))
