"""An opt-in synthetic PPS handoff on the isolated Docker Desktop pilot."""
import argparse
import base64
from contextlib import contextmanager, ExitStack
import json
import os
import re
import select
from pathlib import Path
import secrets
import ssl
import subprocess
import tempfile

from .dispatch_pach import DispatchClient, PYTHON_IMAGE, RegistrationPach, SCOPE, TENANT
from .live_pach import PachError, _encode, _json, _require, _sha
from .live_shell import LiveOpenShell
from .pilot import IMAGE


def certificates(directory, project, *, principals=None, console_proxy=False, manager_pilot=False):
    """Issue local test identities. The short-lived CA never goes to Kubernetes."""
    label = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
    _require(label.fullmatch(project), "Invalid service name")
    _require(type(console_proxy) is bool and (not console_proxy or (
        re.fullmatch(r"pam-tree-[0-9a-f]{10}", project)
        and principals == {"proxy": ("synthetic", project, "observer")})),
        "Expected dedicated Console observer")
    _require(not manager_pilot or (project == "pam-manager" and not console_proxy and principals is None),
             "Expected dedicated agent manager")
    days = "30" if console_proxy or manager_pilot else "1"
    names = ["service", "worker", "manager"]
    if principals is not None:
        _require(isinstance(principals, dict) and principals and "service" not in principals,
                 "Expected named clients")
        for name, (tenant, scope, role) in principals.items():
            _require(all(label.fullmatch(s) for s in (name, tenant, scope))
                     and role in ("manager", "worker", "observer"), "Invalid test identity")
        names = ["service", *principals]

    def openssl(*cmd):
        subprocess.run(["openssl", *cmd], cwd=directory, check=True, timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    (directory / "ca.cnf").write_text("""
[req]
distinguished_name=dn
[dn]
[ca]
basicConstraints=critical,CA:TRUE,pathlen:0
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
""")
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-x509", "-nodes",
            "-keyout", "ca.key", "-out", "ca.crt", "-days", days, "-subj", "/CN=pam-demo-ca",
            "-config", "ca.cnf", "-extensions", "ca")
    pins = {}
    for name in names:
        dest = directory / name
        dest.mkdir()
        (dest / "ca.crt").write_bytes((directory / "ca.crt").read_bytes())
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                "-keyout", f"{name}/tls.key", "-out", "request.csr", "-subj", f"/CN={name}")
        ext = "extendedKeyUsage=clientAuth\n"
        if name == "service":
            ext = ("extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1,"
                   f"DNS:{project}.{SCOPE}.svc\n")
        elif principals is not None:
            tenant, scope, role = principals[name]
            ext += f"subjectAltName=URI:spiffe://pam.local/{tenant}/{scope}/{role}\n"
        ext += ("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
        (directory / "usage").write_text(ext)
        openssl("x509", "-req", "-in", "request.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", days, "-extfile", "usage", "-out", f"{name}/tls.crt")
        pins[name] = _sha(ssl.PEM_cert_to_DER_cert((dest / "tls.crt").read_text()))
    return pins


class PilotCluster:
    def __init__(self, root, project):
        _require(re.fullmatch(r"pam-d-[a-f0-9]{10}", project), "Unexpected pilot project")
        self.project = project
        self.cmd = [str(root / "bin/kubectl"), "--kubeconfig", str(root / "kube/config"),
                    "--context", "docker-desktop", "-n", SCOPE]
        deployment = _json(self.call("get", "deployment/pachd", "-o", "json"))
        _require(deployment["metadata"]["annotations"]["meta.helm.sh/release-name"] == SCOPE
                 and deployment["status"].get("readyReplicas") == 1, "Expected ready local pilot")

    def call(self, *args, data=None):
        with subprocess.Popen([*self.cmd, *args], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                reply, _ = proc.communicate(input=data, timeout=100)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise RuntimeError("Local cluster operation timed out") from None
            _require(proc.returncode == 0, f"Local pilot {args[0]} failed")
            return reply

    def create(self, cleanup, kind, suffix="", **fields):
        name = self.project + suffix
        resource = dict(apiVersion="v1", kind=kind, metadata=dict(name=name, labels={"pam": self.project}),
                        **fields)
        uid = self.call("create", "-f", "-", "-o", "jsonpath={.metadata.uid}", data=_encode(resource))
        _require(uid, "Creation outcome unknown")
        cleanup.callback(self.remove, kind.lower() + "/" + name, uid)

    def remove(self, target, uid):
        # Never adopt or tear down a pre-existing resource with the same name.
        current = self.call("get", target, "--ignore-not-found", "-o", "jsonpath={.metadata.uid}")
        if current:
            _require(current == uid, "Resource identity changed. Check the remaining pilot resources.")
            self.call("delete", target, "--wait=true", "--timeout=60s")

    def install(self, cleanup, directory, pins):
        for role in ("service", "worker"):
            data = {key: base64.b64encode((directory / role / key).read_bytes()).decode()
                    for key in ("tls.key", "tls.crt", "ca.crt")}
            self.create(cleanup, "Secret", "-" + role, data=data, immutable=True)
        code = {name: Path(__file__).with_name(name).read_text(encoding="utf-8")
                for name in ("dispatch_server.py", "dispatch_store.py")}
        self.create(cleanup, "ConfigMap", data={"__init__.py": "", **code}, immutable=True)
        self.create(cleanup, "Service", spec=dict(selector={"pam": self.project},
                    ports=[dict(port=8443, targetPort=8443)], type="ClusterIP"))
        env = dict(PAM_WORKER_SHA256=pins["worker"], PAM_MANAGER_SHA256=pins["manager"],
                   PAM_TENANT=TENANT, PAM_PROJECT=self.project)
        container = dict(
            name="dispatch", image=PYTHON_IMAGE, workingDir="/app",
            command=["python3", "-B", "-S", "-m", "pach_harness.dispatch_server"],
            env=[dict(name=k, value=v) for k, v in env.items()],
            securityContext=dict(readOnlyRootFilesystem=True, allowPrivilegeEscalation=False,
                                 capabilities=dict(drop=["ALL"])),
            resources=dict(requests=dict(cpu="25m", memory="32Mi"), limits=dict(memory="128Mi")),
            volumeMounts=[dict(name="tls", mountPath="/var/run/pam", readOnly=True),
                          dict(name="code", mountPath="/app/pach_harness", readOnly=True),
                          dict(name="data", mountPath="/data")],
            readinessProbe=dict(tcpSocket=dict(port=8443), periodSeconds=2))
        self.create(cleanup, "Pod", spec=dict(
            automountServiceAccountToken=False, enableServiceLinks=False, restartPolicy="Never",
            terminationGracePeriodSeconds=2, nodeSelector={"kubernetes.io/hostname": "desktop-worker"},
            securityContext=dict(runAsNonRoot=True, runAsUser=1500, runAsGroup=1500, fsGroup=1500,
                                 seccompProfile=dict(type="RuntimeDefault")),
            containers=[container], volumes=[
                dict(name="tls", secret=dict(secretName=self.project + "-service", defaultMode=0o440)),
                dict(name="code", configMap=dict(name=self.project)),
                dict(name="data", emptyDir=dict(sizeLimit="32Mi"))]))
        self.call("wait", "--for=condition=Ready", "pod/" + self.project, "--timeout=90s")

    @contextmanager
    def forward(self):
        proc = subprocess.Popen([*self.cmd, "port-forward", "pod/" + self.project,
                                 "--address=127.0.0.1", "18443:8443"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            if not select.select([proc.stdout], [], [], 15)[0] or not proc.stdout.readline().startswith(
                    b"Forwarding from 127.0.0.1:18443"):
                raise RuntimeError("Port forward failed")
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()


def save(path, value):
    with path.open("xb") as stream:
        stream.write(_encode(value))
        stream.flush()
        os.fsync(stream.fileno())


def expect_denial(client, operation, body, status):
    try:
        client(operation, body)
    except PachError as exc:
        if str(exc) == f"{operation} rejected ({status})":
            return
        raise
    raise RuntimeError("Unexpectedly accepted request")


def run(root):
    from .broker_step import TASK, execute
    project = "pam-d-" + secrets.token_hex(5)
    shell = LiveOpenShell(cli=str(root / "os10/bin/openshell"), home=str(root / "home"),
                          gateway="pam-vm", driver="vm", image=IMAGE)
    shell.probe()
    cluster = PilotCluster(root, project)
    case = root / project
    case.mkdir(mode=0o700)
    print("Project", project, flush=True)
    with tempfile.TemporaryDirectory(dir=case) as temp, ExitStack() as cleanup:
        directory = Path(temp)
        pins = certificates(directory, project)
        manager = DispatchClient(directory / "manager")
        worker = DispatchClient(directory / "worker")
        pach = RegistrationPach(project=project, manager=manager, pachctl=root / "bin/pachctl")
        pach.probe()
        cluster.install(cleanup, directory, pins)
        cleanup.enter_context(cluster.forward())
        print("Registration service ready", flush=True)
        pach.provision()
        cleanup.callback(pach._cmd, "stop", "pipeline", "review-notes")
        print("Pipeline pinned", pach.spec_commit, flush=True)
        commit = pach.submit(TASK, lambda binding, packet: save(
            case / "binding.json", dict(binding=binding, packet=packet)))
        print("Published", commit, flush=True)
        binding = pach.dispatch
        proof = pach.verify_and_release()
        print("Verified and released", proof["delivery_id"], flush=True)
        # Exercise duplicate delivery and role separation with the disposable worker identity.
        _require(worker("register", binding) == proof["output"], "Reservation changed")
        claim = dict(binding=binding, reservation_id=proof["output"]["reservation_id"],
                     delivery_id=proof["delivery_id"])
        expect_denial(worker, "claim", claim, 403)
        expect_denial(manager, "register", binding, 403)
        for key in ("delivery_id", "reservation_id"):
            expect_denial(manager, "claim", {**claim, key: secrets.token_hex(16)}, 409)
        _require(manager("inspect", binding)["claims"] == 0, "Rejected claim consumed a grant")
        _require(pach.verify_and_release() == proof, "Duplicate release changed delivery")
        result = execute(manager, shell, binding, proof)
        _require(manager("claim", claim) == dict(claimed=False, delivery_id=proof["delivery_id"]),
                 "Unexpected replay")
        state = manager("inspect", binding)
        _require(state["state"] == "claimed" and
                 all(state[k] == 1 for k in ("reservations", "deliveries", "claims")),
                 "Unexpected dispatch counts")
        save(case / "proof.json", dict(proof=proof, state=state, execution=result))
    print("Verified one reservation, one delivery, one claim and sandbox deletion", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    options = parser.parse_args()
    os.umask(0o077)
    run(options.runtime.resolve(strict=True))
