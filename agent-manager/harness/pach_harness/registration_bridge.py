"""Opt-in, single-writer synthetic handoff. This is not a dispatch RPC endpoint."""
import os
from pathlib import Path
from uuid import UUID

from . import broker_step
from .dispatch_pach import RegistrationPach, TENANT
from .dispatch_server import _arguments
from .dispatch_store import DispatchStore
from .live_pach import _encode, _id, _require, _sha
from .postgres_store import PostgresStore
from .recovery_demo import _durable, _read


def _check_packet(binding, packet):
    identity = {k: binding[k] for k in ("schema", "tenant", "project", "dispatch_id", "attempt_id")}
    expected = dict(identity, task_sha256=_sha(broker_step.TASK))
    _require(_encode(packet) == _encode(expected) and _sha(_encode(packet)) == binding["packet_sha256"],
             "Unexpected registration packet")


class RegistrationBridge:
    """One private case per synthetic project. Reopen by externally pinned ledger ID."""

    def __init__(self, case, store: PostgresStore, ledger_id: str, *, initialize=False):
        self.case, self.store = Path(case), store
        _require(self.case.is_absolute() and store.tenant == TENANT and type(initialize) is bool,
                 "Expected a private synthetic case")
        self.scope = TENANT, store.project
        identity = dict(schema=1, tenant=TENANT, project=store.project, ledger_id=_id(ledger_id))
        if initialize:
            self.case.mkdir(mode=0o700)
        _require(not self.case.is_symlink() and self.case.is_dir()
                 and self.case.stat().st_uid == os.getuid() and not self.case.stat().st_mode & 0o077,
                 "Unsafe bridge directory")
        if initialize:
            _durable(self.case, "bridge.json", identity)
        else:
            _require(_encode(_read(self.case, "bridge.json")) == _encode(identity), "Wrong case")
        self.ledger = DispatchStore(self.case / "dispatch.db", ledger_id=ledger_id, initialize=initialize)

    def close(self):
        self.ledger.close()

    def manager(self, operation, body):
        """Only the native registration client uses this local manager binding."""
        _require(operation in ("bind", "inspect", "release"), "Denied registration method")
        args = _arguments(_encode(body), operation, self.scope)
        return getattr(self.ledger, operation)(*args)

    def _client(self, pach):
        _require(isinstance(pach, RegistrationPach) and pach.manager == self.manager
                 and pach.project == self.store.project, "Mismatched registration client")

    def submit(self, pach: RegistrationPach):
        self._client(pach)
        # Reserve this case before StartCommit. A lost start must never open another head.
        _durable(self.case, "started.json", dict(project=pach.project, spec_commit=pach.spec_commit))

        def pin(binding, packet):
            _arguments(_encode(binding), "bind", self.scope)
            _check_packet(binding, packet)
            record = dict(binding=binding, packet=packet)
            _durable(self.case, "binding.json", record)
            # Pin the intent before RegistrationPach binds the ledger or sends bytes.
            # No outbox entry may become eligible until native verification succeeds.
            with self.store._transaction() as cur:
                cur.execute("SELECT pam.open_run(%s::uuid,%s::text,%s::pam.sha256)",
                            (UUID(binding["dispatch_id"]), pach.project, _sha(_encode(record))))
                run_id, = cur.fetchone()
            _durable(self.case, "pin.json", dict(run_id=run_id.hex))

        commit = pach.submit(broker_step.TASK, pin)
        _require(commit == pach.dispatch["input_commit"], "Unexpected upload")
        _durable(self.case, "uploaded.json", dict(commit=commit))
        return commit

    def _intent(self):
        record = _read(self.case, "binding.json")
        binding, packet = record["binding"], record["packet"]
        _arguments(_encode(binding), "bind", self.scope)
        _check_packet(binding, packet)
        _require(_read(self.case, "started.json") == dict(project=self.store.project,
                                                           spec_commit=binding["spec_commit"])
                 and _read(self.case, "uploaded.json") == dict(commit=binding["input_commit"]),
                 "Upload not verified")
        request = UUID(binding["dispatch_id"]), _sha(_encode(record))
        with self.store._transaction() as cur:
            cur.execute("""SELECT run_id FROM pam.runs WHERE tenant_id=%s::text AND project=%s::text
                           AND request_id=%s::uuid AND request_sha256=%s::pam.sha256""",
                        (*self.scope, *request))
            row = cur.fetchone()
        _require(row and _read(self.case, "pin.json") == dict(run_id=row[0].hex), "Unbound intent")
        return binding, packet, request, row[0]

    def verify(self, pach: RegistrationPach):
        self._client(pach)
        binding, _, _, _ = self._intent()
        _require(binding == pach.dispatch, "Different registration")

        def retain(proof):
            broker_step._verify_native(binding, proof)
            _durable(self.case, "native.json", proof)

        proof = pach.verify_and_release(before_release=retain)
        self._release(binding, proof)
        _durable(self.case, "release.json", proof)
        return proof

    def _proof(self, binding, proof):
        _, reservation, delivery = broker_step._verify(binding, proof)
        native = _read(self.case, "native.json")
        broker_step._verify_native(binding, native)
        detached = {key: value for key, value in proof.items() if key != "delivery_id"}
        _require(_encode(detached) == _encode(native), "Native proof changed")
        return reservation, delivery

    def _release(self, binding, proof):
        reservation, delivery = self._proof(binding, proof)
        expected = dict(state="released", reservations=1, deliveries=1, claims=0, receipt=proof["output"])
        _require(self.ledger.inspect(binding) == expected, "Expected an unclaimed release")
        # Reading the existing idempotent release also checks the opaque delivery ID.
        _require(self.ledger.release(binding, proof["output"]) == dict(state="released", delivery_id=delivery),
                 "Delivery identity changed")
        return reservation, delivery

    def execute(self, reader: RegistrationPach, shell, worker: UUID):
        """Recheck the native artifacts with a fresh client, then admit one broker claim."""
        self._client(reader)
        _require(type(worker) is UUID and not os.path.lexists(self.case / "delivery.json"),
                 "Already attempted or invalid worker")
        binding, packet, request, run_id = self._intent()
        unconfirmed = not os.path.lexists(self.case / "release.json")
        saved = _read(self.case, "native.json" if unconfirmed else "release.json")
        proof = reader.recover_release(binding, packet, saved, unconfirmed=unconfirmed)
        reservation, delivery = self._release(binding, proof)
        if unconfirmed:
            _durable(self.case, "release.json", proof)
        call, payload = UUID(binding["attempt_id"]), _sha(_encode(proof))
        record = self.store.enqueue_existing(run_id, *request, call, payload)
        _require(record.run_id == run_id and record.state == "queued", "Delivery held")
        _durable(self.case, "delivery.json", dict(delivery_id=record.delivery_id.hex))

        def claim(operation, body):
            _require(operation == "claim", "Only broker claim permitted")
            args = _arguments(_encode(body), operation, self.scope)
            _require(args == (binding, reservation, delivery), "Unexpected claim")
            return self.ledger.claim(*args)

        def attempt(item):
            _require(item.delivery_id == record.delivery_id and item.run_id == run_id
                     and (item.request_id, item.request_sha256) == request and item.call_id == call
                     and item.payload_sha256 == payload and item.state == "in_flight", "Wrong dispatch")
            execution = broker_step.execute(claim, shell, binding, proof)
            _durable(self.case, "execution.json", execution)
            reply = self.ledger.complete(binding, reservation, delivery, execution)
            _require(reply == dict(state="completed", delivery_id=delivery), "Unconfirmed completion")
            self._completed(binding, proof, execution)
            return _sha(_encode(execution))

        return self.store.dispatch(record.delivery_id, worker, attempt, seconds=300)

    def _completed(self, binding, proof, execution):
        _, delivery = self._proof(binding, proof)
        expected = dict(state="completed", reservations=1, deliveries=1, claims=1,
                        receipt=proof["output"], execution=execution)
        _require(execution["delivery_id"] == delivery and
                 _encode(self.ledger.inspect(binding)) == _encode(expected), "Execution mismatch")

    def status(self):
        """Read-only. A missing checkpoint remains on hold, never permission to retry."""
        for name, phase in (("uploaded", "upload"), ("native", "verification"),
                            ("release", "verification"), ("delivery", "dispatch"),
                            ("execution", "execution")):
            if not os.path.lexists(self.case / (name + ".json")):
                return phase + "_hold"
        binding, _, request, run_id = self._intent()
        proof = _read(self.case, "release.json")
        execution = _read(self.case, "execution.json")
        self._completed(binding, proof, execution)
        item = self.store.inspect(UUID(_id(_read(self.case, "delivery.json")["delivery_id"])))
        _require((item.request_id, item.request_sha256) == request and item.run_id == run_id
                 and item.call_id == UUID(binding["attempt_id"]) and item.payload_sha256 == _sha(_encode(proof)),
                 "Mismatched PostgreSQL delivery")
        return ("confirmed" if item.state == "confirmed" and item.receipt_sha256 == _sha(_encode(execution))
                else "execution_hold")
