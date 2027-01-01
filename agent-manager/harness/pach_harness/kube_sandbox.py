"""A credentialed broker for single-use, data-only Kubernetes guests.

Create the Job without any conversation data. Check the admitted Pod and
network policy before releasing one immutable, Pod-UID-bound input. The
fixed guest has no token, network, external dependencies or executable
inputs. A termination message replaces stdout to avoid collecting results
in container logs. The namespace, admission chain and CNI must be trusted.
"""
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import secrets
import ssl
from textwrap import indent
import time
from urllib.parse import urlencode

from . import kube_model, mcp_agents, mcp_llm
from .chat_adapter import decode
from .mcp_agents import AgentError

_SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_UID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_DIGEST = r"[0-9a-f]{64}"
_ATTEMPT = "pam.pachyderm.com/attempt"
_NONCE = "pam.pachyderm.com/claim"
_ERROR = "Sandbox execution unconfirmed. Inspect the original Job before retrying."
_VERSION = "batch/v1"
_TIMEOUT = 240
# Kubernetes termination messages are bounded. Send digests for the exact
# input echo and model prompt, which the broker can independently verify.
_BEFORE = r"""
import contextlib, hashlib, io, json, os, pathlib, sys
payload = json.loads(pathlib.Path('/input/request').read_bytes())
if os.environ['POD_UID'] != payload['pod']:
    raise SystemExit(2)
packet = payload['request']
sys.stdin = io.StringIO(json.dumps(packet))
output = io.StringIO()
with contextlib.redirect_stdout(output):
"""
_AFTER = r"""
reply = json.loads(output.getvalue())
if reply['id'] != packet['id']:
    raise SystemExit(2)
if 'messages' in reply:
    text = json.dumps(reply['messages'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
else:
    result = reply['result']
    if result['isError'] is not False:
        raise SystemExit(2)
    item, = result['content']
    text = item['text']
digest = hashlib.sha256(text.encode()).hexdigest()
if 'messages' in reply or packet['params']['name'] == 'record':
    text = ''
pathlib.Path('/dev/termination-log').write_bytes((digest + text).encode())
"""


def _source(language):
    program = mcp_llm._SOURCE if language else mcp_agents._SOURCE
    return _BEFORE + indent(program, "    ") + "\n" + _AFTER


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(data):
    return sha256(_encode(data)).hexdigest()


def _require(condition):
    if not condition:
        raise AgentError(_ERROR)


@dataclass(frozen=True)
class Settings:
    namespace: str
    service_account: str
    release: str
    image: str
    runtime: str

    @classmethod
    def load(cls):
        obj = cls(*(os.environ["PAM_SANDBOX_" + key] for key in
                    ("NAMESPACE", "SERVICE_ACCOUNT", "RELEASE", "IMAGE")),
                  os.environ.get("PAM_SANDBOX_RUNTIME_CLASS", ""))
        _require(re.fullmatch(_LABEL, obj.namespace)
                 and all(re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", v)
                         for v in (obj.service_account, obj.release, obj.runtime or "default"))
                 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:_/-]*@sha256:" + _DIGEST, obj.image))
        return obj

    def pod(self, name, language):
        security = dict(runAsNonRoot=True, runAsUser=1500, runAsGroup=1500,
                        seccompProfile=dict(type="RuntimeDefault"))
        container = dict(name="agent", image=self.image, imagePullPolicy="IfNotPresent",
                         command=["/usr/local/bin/python3", "-I", "-B", "-S", "-c", _source(language)],
                         securityContext=dict(**security, readOnlyRootFilesystem=True,
                                              allowPrivilegeEscalation=False, privileged=False,
                                              capabilities=dict(drop=["ALL"])),
                         terminationMessagePath="/dev/termination-log", terminationMessagePolicy="File",
                         resources=dict(requests=dict(cpu="25m", memory="32Mi"),
                                        limits=dict(cpu="500m", memory="128Mi")),
                         env=[dict(name="POD_UID", valueFrom=dict(fieldRef=dict(
                             apiVersion="v1", fieldPath="metadata.uid")))],
                         volumeMounts=[dict(name="request", mountPath="/input", readOnly=True)])
        pod = dict(serviceAccountName=self.service_account, automountServiceAccountToken=False,
                   restartPolicy="Never", enableServiceLinks=False, terminationGracePeriodSeconds=2,
                   activeDeadlineSeconds=_TIMEOUT, securityContext=security, containers=[container],
                   volumes=[dict(name="request", configMap=dict(name=name, defaultMode=0o444))])
        if self.runtime:
            pod["runtimeClassName"] = self.runtime
        return pod

    def policy(self):
        return _digest(dict(namespace=self.namespace, release=self.release, network="deny-all",
                            data=self.pod("request", False), language=self.pod("request", True)))


def valid_receipt(box, attempt_id):
    """The authenticated worker attests disposal under the configured Kubernetes policy."""
    try:
        settings = Settings.load()
        return (type(box) is dict and box.keys() == {"driver", "version", "sandbox_id", "attempt_id", "image",
                "job_uid", "deleted", "revision", "policy_sha256", "step_sha256"}
                and box["driver"] == "kubernetes" and box["version"] == _VERSION
                and box["attempt_id"] == attempt_id and box["image"] == settings.image
                and box["deleted"] is True and type(box["revision"]) is int and box["revision"] == 1
                and box["policy_sha256"] == settings.policy()
                and bool(re.fullmatch(_UID, box["job_uid"])) and bool(re.fullmatch(_UID, box["sandbox_id"]))
                and box["sandbox_id"] != box["job_uid"] and bool(re.fullmatch(_DIGEST, box["step_sha256"])))
    except (AgentError, TypeError, KeyError):
        return False


class API:
    def __init__(self, settings):
        _require((_SA / "namespace").read_text().strip() != settings.namespace)
        self.ctx = ssl.create_default_context(cafile=str(_SA / "ca.crt"))
        self.prefix = "/namespaces/" + settings.namespace + "/"

    def call(self, method, resource, suffix="", body=None):
        group = {"jobs": "/apis/batch/v1", "networkpolicies": "/apis/networking.k8s.io/v1"}.get(resource, "/api/v1")
        conn = HTTPSConnection("kubernetes.default.svc", 443, timeout=8, context=self.ctx)
        try:
            # Read the projected token for every request so kubelet rotation works.
            headers = {"Authorization": "Bearer " + (_SA / "token").read_text().strip(),
                       "Content-Type": "application/json"}
            conn.request(method, group + self.prefix + resource + suffix,
                         _encode(body) if body is not None else None, headers)
            with conn.getresponse() as response:
                if response.status == 404 and method in ("GET", "DELETE") and suffix.startswith("/"):
                    return None
                _require(200 <= response.status < 300)
                return decode(response.read((2 << 20) + 1))
        finally:
            conn.close()

    def deny_all(self):
        policies = self.call("GET", "networkpolicies")
        _require(not policies["metadata"].get("continue") and policies["items"])
        for policy in policies["items"]:
            spec = policy["spec"]
            _require(spec["podSelector"] == {} and set(spec["policyTypes"]) == {"Ingress", "Egress"}
                     and not spec.get("ingress") and not spec.get("egress")
                     and not policy["metadata"].get("deletionTimestamp"))


def probe():
    try:
        API(Settings.load()).deny_all()
        return kube_model.configured()
    except (AgentError, HTTPException, KeyError, ValueError, OSError, TypeError, AttributeError):
        raise OSError("Check the sandbox namespace, deny-all policy and model configuration.") from None


def _match_pod(actual, requested):
    """Allow API defaulting but reject added identities, mounts, hooks or execution channels."""
    for key in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace", "initContainers", "ephemeralContainers"):
        _require(not actual.get(key))
    for key in ("restartPolicy", "serviceAccountName", "runtimeClassName", "volumes", "securityContext",
                "activeDeadlineSeconds", "enableServiceLinks", "automountServiceAccountToken"):
        _require(actual.get(key) == requested.get(key))
    container, = actual["containers"]
    expected, = requested["containers"]
    for key in ("args", "envFrom", "lifecycle", "startupProbe", "livenessProbe", "readinessProbe",
                "stdin", "tty", "volumeDevices", "ports"):
        _require(not container.get(key))
    _require(all(container.get(k) == v for k, v in expected.items()))


class Attempt:
    def __init__(self, settings, api, attempt_id, language):
        self.settings = settings
        self.api = api
        self.key = attempt_id
        self.nonce = secrets.token_hex(16)
        self.name = "pam-" + attempt_id
        self.labels = {"app.kubernetes.io/instance": settings.release,
                       "app.kubernetes.io/component": "sandbox", _ATTEMPT: attempt_id, _NONCE: self.nonce}
        self.pod = settings.pod(self.name, language)
        self.uid = None
        self.pod_uid = None
        self.released = False
        self.config_uid = None

    def _owned(self, obj):
        meta = obj["metadata"]
        _require(meta["name"] == self.name and meta["namespace"] == self.settings.namespace
                 and all(meta["labels"].get(k) == v for k, v in self.labels.items())
                 and re.fullmatch(_UID, meta["uid"]))
        return meta["uid"]

    def _pods(self):
        query = urlencode({"labelSelector": _NONCE + "=" + self.nonce})
        rows = self.api.call("GET", "pods", "?" + query)
        _require(not rows["metadata"].get("continue"))
        return rows["items"]

    def _observe(self, pod):
        meta = pod["metadata"]
        owner, = meta["ownerReferences"]
        _require(owner["uid"] == self.uid and owner["kind"] == "Job" and owner["name"] == self.name
                 and owner["controller"] is True and not meta.get("deletionTimestamp")
                 and re.fullmatch(_UID, meta["uid"])
                 and all(meta["labels"].get(k) == v for k, v in self.labels.items()))
        _match_pod(pod["spec"], self.pod)
        _require(self.pod_uid in (None, meta["uid"]))
        self.pod_uid = meta["uid"]

    def _release(self, request):
        self.api.deny_all()
        ref = dict(apiVersion=_VERSION, kind="Job", uid=self.uid, name=self.name)
        data = _encode(dict(pod=self.pod_uid, request=request)).decode()
        config = dict(apiVersion="v1", kind="ConfigMap", immutable=True,
                      metadata=dict(name=self.name, labels=self.labels, ownerReferences=[ref]),
                      data=dict(request=data))
        self.released = True
        obj = self.api.call("POST", "configmaps", body=config)
        self.config_uid = self._owned(obj)
        _require(obj["immutable"] is True and obj["data"] == config["data"]
                 and obj["metadata"]["ownerReferences"] == [ref])

    def _delete(self, resource):
        # A lost create response must never trigger a second create. Reconcile
        # only our nonce and delete with an immutable UID precondition.
        obj = self.api.call("GET", resource, "/" + self.name)
        if obj is None:
            return
        uid = self._owned(obj)
        if resource == "jobs":
            _require(self.uid in (None, uid))
            self.uid = uid
        else:
            owner, = obj["metadata"]["ownerReferences"]
            _require(self.config_uid in (None, uid) and owner["kind"] == "Job"
                     and owner["uid"] == self.uid and owner["name"] == self.name)
        body = dict(apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=uid),
                    propagationPolicy="Foreground")
        self.api.call("DELETE", resource, "/" + self.name, body)

    def _cleanup(self):
        try:
            if self.released:
                self._delete("configmaps")
        finally:
            self._delete("jobs")
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if (self.api.call("GET", "jobs", "/" + self.name) is None
                    and (not self.released or self.api.call("GET", "configmaps", "/" + self.name) is None)
                    and (not self.uid or not self._pods())):
                return
            time.sleep(1)
        raise AgentError("Sandbox deletion unconfirmed. Inspect the original Job and its Pod.")

    def run(self, request, check):
        timeout = self.pod["activeDeadlineSeconds"]
        _require(type(timeout) is int and 1 <= timeout <= 420)
        template = dict(metadata=dict(labels=self.labels), spec=self.pod)
        job = dict(apiVersion=_VERSION, kind="Job", metadata=dict(name=self.name, labels=self.labels),
                   spec=dict(backoffLimit=0, parallelism=1, completions=1, activeDeadlineSeconds=timeout,
                             ttlSecondsAfterFinished=120, template=template))
        check()
        self.api.deny_all()
        try:
            created = self.api.call("POST", "jobs", body=job)
            self.uid = self._owned(created)
            _require(all(created["spec"][key] == value for key, value in job["spec"].items() if key != "template"))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                check()
                pods = self._pods()
                if pods:
                    pod, = pods
                    self._observe(pod)
                    status = pod.get("status", {})
                    _require(status.get("phase") != "Failed")
                    if not self.released:
                        _require(status.get("phase", "Pending") == "Pending")
                        check()
                        self._release(request)
                    elif status.get("phase") == "Succeeded":
                        state, = status["containerStatuses"]
                        final = state["state"]["terminated"]
                        _require(state["name"] == "agent" and state["restartCount"] == 0 and final["exitCode"] == 0)
                        return final["message"]
                time.sleep(1)
            raise AgentError("Sandbox Job timed out.")
        finally:
            self._cleanup()


def _request(task):
    kind, key = task["kind"], task["attempt_id"]
    message, inputs = task["message"], task["inputs"]
    language = kind in mcp_llm.AGENTS
    mcp_agents._validate(key, kind, message, inputs, mcp_llm.AGENTS if language else mcp_agents.AGENTS)
    messages = None
    if language:
        _require(task["model"] == os.environ["PAM_MODEL_NAME"] and type(task["budget"]) is int
                 and 64 <= task["budget"] <= 512)
        snippets = {name: mcp_llm._excerpt(value, 2048 // len(inputs)) for name, value in inputs.items()}
        args = dict(message=message, inputs=snippets)
        for field in ("instructions", "memory"):
            value = task[field]
            _require(type(value) is str and len(value) <= 1000 and not re.search(r"[\x00\ud800-\udfff]", value))
        if task["instructions"] or task["memory"]:
            args.update(instructions=task["instructions"], memory=task["memory"])
        messages = [dict(role="system", content=mcp_llm._ROLES[kind] + mcp_llm._SYSTEM),
                    dict(role="user", content=json.dumps(args, ensure_ascii=False, sort_keys=True))]
        _require(sum(len(m["content"].encode()) for m in messages) <= 7400)
    else:
        if kind == "record":
            inputs = {}
        args = dict(message=message if not inputs else "", inputs=inputs)
    packet = dict(jsonrpc="2.0", id=key, method="tools/call", params=dict(name=kind, arguments=args))
    return packet, messages


def invoke(task, check):
    request, messages = _request(task)
    key = task["attempt_id"]
    settings = Settings.load()
    attempt = Attempt(settings, API(settings), key, messages is not None)
    try:
        result = attempt.run(request, check)
    except (OSError, HTTPException, KeyError, ValueError, TypeError, AttributeError):
        raise AgentError(_ERROR) from None
    check()
    box = dict(driver="kubernetes", version=_VERSION, sandbox_id=attempt.pod_uid, job_uid=attempt.uid,
               attempt_id=key, image=settings.image, revision=1, deleted=True,
               policy_sha256=settings.policy(), step_sha256=_digest(request))
    _require(valid_receipt(box, key))
    # The guest may propose only the exact prompt authorized by this lease.
    if messages is not None:
        _require(result == _digest(messages))
        return dict(sandbox=box, **kube_model.complete(messages, task["budget"], check))
    if task["kind"] == "record":
        text = task["message"]
        _require(result == sha256(text.encode()).hexdigest())
    else:
        text = result[64:]
        _require(mcp_agents._text(text, 3072) and sha256(text.encode()).hexdigest() == result[:64])
    return dict(text=text, sandbox=box)
