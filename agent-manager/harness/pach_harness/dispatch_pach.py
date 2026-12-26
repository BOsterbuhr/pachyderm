"""Host side of a single prebound, authenticated registration pipeline."""
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
import ssl
import uuid

from .live_pach import LivePach, PachError, _encode, _id, _json, _require, _sha

PYTHON_IMAGE = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
TENANT = "synthetic"
SCOPE = "pam-e237-pilot"


class DispatchClient:
    """Caller supplies the isolated CA and role key. No redirects, proxies or implicit retries."""
    def __init__(self, directory):
        directory = Path(directory)
        self.context = ssl.create_default_context(cafile=str(directory / "ca.crt"))
        self.context.load_cert_chain(directory / "tls.crt", directory / "tls.key")

    def __call__(self, action, body):
        _require(action in ("register", "bind", "release", "claim", "complete", "inspect"), "Unknown method")
        client = HTTPSConnection("127.0.0.1", 18443, context=self.context, timeout=10)
        try:
            client.request("POST", f"/v1/{action}", body=_encode(body),
                           headers={"Content-Type": "application/json"})
            response = client.getresponse()
            if response.status != 200:
                raise PachError(f"{action} rejected ({response.status})")
            raw = response.read(16385)
            _require(len(raw) <= 16384, "Oversized response")
            return _json(raw)
        except (HTTPException, OSError) as exc:
            raise PachError(f"{action} outcome unknown. Inspect before proceeding.") from exc
        finally:
            client.close()


class RegistrationPach(LivePach):
    """The worker may register only. The manager verifies native evidence before release."""
    def __init__(self, *, project, manager, pachctl, node="desktop-worker", timeout=180,
                 credentials=None):
        super().__init__("grpc://127.0.0.1:30650", project=project, image=PYTHON_IMAGE,
                         pachctl=pachctl, node=node, timeout=timeout, credentials=credentials)
        self.manager = manager
        self._dispatch = None
        self._recovery_state = None

    def _transform(self):
        worker = Path(__file__).with_name("register_worker.py").read_text(encoding="utf-8")
        return dict(image=PYTHON_IMAGE, cmd=["python3", "-I", "-B", "-S", "-c", worker],
                    env={"PAM_PROJECT": self.project, "PAM_TENANT": TENANT,
                         "PAM_ENDPOINT": f"https://{self.project}.{SCOPE}.svc:8443"},
                    secrets=[{"name": self.project + "-worker", "mountPath": "/var/run/pam"}])

    def _job_transform(self):
        # pachctl's raw job reports use protobuf field names.
        transform = self._spec["transform"]
        secret, = transform["secrets"]
        return dict(transform, secrets=[dict(name=secret["name"], mount_path=secret["mountPath"])])

    @property
    def spec_commit(self):
        return _id(self._spec_id)

    @property
    def dispatch(self):
        _require(self._dispatch, "No binding")
        return dict(self._dispatch)

    def submit(self, task, save, *, run_id=None):
        """Persist host intent before the authenticated bind and before uploading task bytes."""
        _require(isinstance(task, bytes) and 0 < len(task) <= 32768, "Expected bounded task bytes")
        with self._lock:
            _require(self._dispatch is None and not self._blocked, "One dispatch per pilot")
            packet = dict(schema=1, tenant=TENANT, project=self.project,
                          dispatch_id=uuid.uuid4().hex if run_id is None else _id(run_id),
                          attempt_id=uuid.uuid4().hex,
                          task_sha256=_sha(task))

            def authorize(project, spec, repo, commit, size, sha):
                _require(project == self.project and spec == self.spec_commit and repo == "tasks"
                         and size == len(_encode(packet)) and sha == _sha(_encode(packet)),
                         "Unexpected prebinding")
                self._dispatch = dict(schema=1, tenant=TENANT, project=project,
                                      dispatch_id=packet["dispatch_id"], attempt_id=packet["attempt_id"],
                                      input_commit=commit, spec_commit=spec, packet_sha256=sha)
                save(self.dispatch, dict(packet))
                _require(self.manager("bind", self.dispatch) == {"state": "bound"}, "Binding failed")

            self.before_upload = authorize
            return super().publish(packet)

    def publish(self, packet):
        raise PachError("Submit the host task through submit()")

    def _inspect(self, request):
        state = self.manager("inspect", request)
        if self._recovery_state is not None:
            _require(_encode(state) == self._recovery_state, "Expected one unclaimed release")
        return state

    def _output(self, commit, binding):
        request = self.dispatch
        _require(request["input_commit"] == commit and request["packet_sha256"] == binding[1],
                 "Unbound input")
        receipt = self._inspect(request).get("receipt")
        _require(isinstance(receipt, dict), "No reservation")
        expected = _encode(dict(request, reservation_id=_id(receipt.get("reservation_id"))))
        _require(_encode(receipt) == expected, "Mismatched reservation")
        return "/receipt.json", (len(expected), _sha(expected))

    def verify_and_release(self, *, before_release=None):
        """Persist a detached native proof, when requested, before contacting the outbox."""
        with self._lock:
            request = self.dispatch
            commit = request["input_commit"]
            revision = self._revision(allow_stopped=self._recovery_state is not None)
            _require(revision == request["spec_commit"], "Revision changed")
            self._read("tasks", commit, "/task.json", self._bindings["tasks", commit])
            proof = self.wait(commit)
            if before_release is not None:
                before_release(_json(_encode(proof)))
            result = self.manager("release", dict(binding=request, receipt=proof["output"]))
            _require(result.get("state") == "released", "Release unconfirmed")
            return dict(proof, delivery_id=_id(result.get("delivery_id")))

    def recover_release(self, binding, packet, proof, *, unconfirmed=False):
        """Recheck an existing release. Only a pre-release journal lacks the delivery ID."""
        from .broker_step import _verify, _verify_native

        with self._lock:
            _require(self._spec_id is None and self._dispatch is None and self._recovery_state is None
                     and not self._bindings and not self._blocked, "Recovery requires a fresh client")
            try:
                _require(type(unconfirmed) is bool, "Expected a boolean recovery mode")
                if unconfirmed:
                    request, reservation = _verify_native(binding, proof)
                else:
                    request, reservation, _ = _verify(binding, proof)
                _require(request["project"] == self.project, "Wrong recovery project")
                expected = _encode(proof)
                # _verify_native reconstructs the canonical packet and pins its digest to TASK.
                raw = _encode(packet)
                _require(_sha(raw) == request["packet_sha256"], "Wrong recovery packet")
                self._recovery_state = _encode(dict(
                    state="released", reservations=1, deliveries=1, claims=0,
                    receipt=dict(request, reservation_id=reservation)))
                self._inspect(request)
                self._spec_id = request["spec_commit"]
                self._dispatch = request
                self._bindings["tasks", request["input_commit"]] = (len(raw), request["packet_sha256"])
                verified = self.verify_and_release()
                _verify(request, verified)
                observed = dict(verified)
                if unconfirmed:
                    del observed["delivery_id"]
                _require(_encode(observed) == expected, "Release changed during recovery")
                self._inspect(request)
                return verified
            finally:
                # Never leave a partially reconstructed binding available for another operation.
                self._recovery_state = None
                self._blocked.add("tasks")
                self._dispatch = None
                self._bindings.clear()
                self._spec_id = None
