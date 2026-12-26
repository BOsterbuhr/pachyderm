"""Single-operator dispatch recovery on the synthetic Docker Desktop pilot.

The claim survives both normal exit and failed launches. Only the first pod
of a fresh install may initialize the ledger. A restart replaces that pod,
while restore reconnects a retained claim using newly issued credentials.
"""
from copy import deepcopy
import json

from .dispatch_demo import PilotCluster
from .dispatch_pach import SCOPE
from .live_pach import _encode, _json, _require, _sha


_UID = "jsonpath={.metadata.uid}"
_LEDGER = "pam.pachyderm.io/ledger-id"
_POLICY = "pam.pachyderm.io/policy-sha256"


class PersistentCluster(PilotCluster):
    """Use a fresh instance per install or restore and one ExitStack for cleanup."""

    def install(self, cleanup, directory, pins, *, ledger_id, policy):
        return self._start(cleanup, directory, pins, ledger_id, policy, None)

    def restore(self, cleanup, directory, pins, *, ledger_id, policy, pvc_uid):
        _require(isinstance(pvc_uid, str) and pvc_uid, "Expected a retained PVC UID")
        return self._start(cleanup, directory, pins, ledger_id, policy, pvc_uid)

    def _start(self, cleanup, directory, pins, ledger_id, policy, pvc_uid):
        _require(not hasattr(self, "_owned"), "Use a fresh pilot for each installation")
        _require(isinstance(ledger_id, str) and ledger_id, "Missing ledger identity")
        _require(isinstance(policy, dict) and policy, "Missing identity policy")
        self._owned = {}
        self._ledger_id = ledger_id
        self._claim = self.project + "-ledger"
        self._policy = self.project + "-policy"
        self._pod = "pod/" + self.project
        self._volume = None
        self._initialize = pvc_uid is None
        # No storageClassName or volumeName: use the cluster's default provisioner.
        # Never register cleanup for this PVC, even if readiness later times out.
        self.pvc_uid = pvc_uid or self._create(
            "PersistentVolumeClaim", self._claim, annotations={_LEDGER: ledger_id},
            spec=dict(accessModes=["ReadWriteOnce"], volumeMode="Filesystem",
                      resources=dict(requests=dict(storage="128Mi"))))
        self._check_claim(bound=not self._initialize)
        raw = _encode(policy)
        self._policy_digest = _sha(raw)
        self.create(cleanup, "ConfigMap", "-policy", data={"policy.json": raw.decode()})
        # Reuse the exact service, immutable TLS secrets, pinned image, server
        # modules, security context and readiness check of the original demo.
        super().install(cleanup, directory, pins)
        return self._ready()

    def _check_claim(self, *, bound):
        claim = _json(self.call("get", "pvc/" + self._claim, "-o", "json"))
        meta = claim["metadata"]
        spec = claim["spec"]
        _require(meta.get("uid") == self.pvc_uid and not meta.get("deletionTimestamp")
                 and meta.get("labels", {}).get("pam") == self.project
                 and meta.get("annotations", {}).get(_LEDGER) == self._ledger_id
                 and spec.get("accessModes") == ["ReadWriteOnce"]
                 and spec.get("volumeMode") == "Filesystem", "Unexpected ledger claim")
        # WaitForFirstConsumer claims can legitimately be Pending before pod one.
        if bound:
            volume = spec.get("volumeName")
            _require(claim.get("status", {}).get("phase") == "Bound" and volume
                     and self._volume in (None, volume), "Ledger volume unavailable or changed")
            self._volume = volume

    def _create(self, kind, name, *, annotations=None, **fields):
        metadata = dict(name=name, labels={"pam": self.project})
        if annotations:
            metadata["annotations"] = annotations
        body = dict(apiVersion="v1", kind=kind, metadata=metadata, **fields)
        uid = self.call("create", "-f", "-", "-o", _UID, data=_encode(body)).decode()
        _require(uid, "Creation outcome unknown")
        return uid

    def create(self, cleanup, kind, suffix="", **fields):
        # PilotCluster.install builds the complete ephemeral pod template.
        if kind == "Pod":
            self._template = fields["spec"]
            self._launch(cleanup, initialize=self._initialize)
        else:
            self._transient(cleanup, kind, self.project + suffix, **fields)

    def _transient(self, cleanup, kind, name, **fields):
        _require(kind in {"Pod", "Service", "Secret", "ConfigMap"}, "Unexpected transient resource")
        target = kind.lower() + "/" + name
        uid = self._create(kind, name, **fields)
        self._owned[target] = uid
        cleanup.callback(self._remove, target, uid)
        return uid

    def _launch(self, cleanup, *, initialize):
        self._check_claim(bound=not initialize)
        spec = deepcopy(self._template)
        data, = [v for v in spec["volumes"] if v["name"] == "data"]
        del data["emptyDir"]
        data["persistentVolumeClaim"] = dict(claimName=self._claim)
        source = dict(configMap=dict(name=self._policy, items=[dict(key="policy.json", path="policy.json")]))
        spec["volumes"].append(dict(name="policy", projected=dict(defaultMode=0o440, sources=[source])))
        container, = spec["containers"]
        # A directory mount, unlike subPath, receives projected ConfigMap updates.
        container["volumeMounts"].append(dict(name="policy", mountPath="/etc/pam", readOnly=True))
        # Policy mode must never fall back to the legacy single-tenant pins.
        container["env"] = [
            dict(name="PAM_IDENTITY_POLICY", value="/etc/pam/policy.json"),
            dict(name="PAM_LEDGER_ID", value=self._ledger_id),
            dict(name="PAM_LEDGER_INIT", value="1" if initialize else "0"),
        ]
        self.pod_uid = self._transient(cleanup, "Pod", self.project,
                                       annotations={_POLICY: self._policy_digest}, spec=spec)

    def _current(self, target):
        return self.call("get", target, "--ignore-not-found", "-o", _UID).decode()

    def _ready(self):
        pod = _json(self.call("get", self._pod, "-o", "json"))
        _require(pod["metadata"].get("uid") == self.pod_uid and not pod["metadata"].get("deletionTimestamp"),
                 "Unexpected ready pod identity")
        claims = [v.get("persistentVolumeClaim", {}).get("claimName")
                  for v in pod["spec"]["volumes"] if v["name"] == "data"]
        _require(claims == [self._claim], "Unexpected dispatch data volume")
        self._check_claim(bound=True)
        return self.pod_uid

    def _remove(self, target, uid, *, required=False):
        # Earlier ExitStack callbacks may refer to a pod already replaced.
        if self._owned.get(target) != uid:
            _require(not required, "Pod no longer owned")
            return
        current = self._current(target)
        if current or required:
            _require(current == uid, "Pilot resource identity changed")
            kind, name = target.split("/")
            # Enforce identity in the DELETE request too, even if the name is
            # reused after the read. Raw deletion needs an explicit wait.
            uri = f"/api/v1/namespaces/{SCOPE}/{kind}s/{name}"
            options = dict(apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=uid))
            self.call("delete", "--raw", uri, "-f", "-", data=_encode(options))
            self.call("wait", "--for=delete", target, "--timeout=60s")
        del self._owned[target]

    def restart(self, cleanup):
        """Call outside forward(). Keep credentials, policy and bound volume."""
        self._check_claim(bound=True)
        previous = self.pod_uid
        self._remove(self._pod, previous, required=True)
        for target, uid in self._owned.items():
            _require(self._current(target) == uid, "Dispatch dependency changed")
        self._launch(cleanup, initialize=False)
        _require(self.pod_uid != previous, "Pod was not replaced")
        self.call("wait", "--for=condition=Ready", self._pod, "--timeout=90s")
        return self._ready()

    def _patch(self, target, path, value):
        uid = self._owned[target]
        patch = [dict(op="test", path="/metadata/uid", value=uid),
                 dict(op="replace", path=path, value=value)]
        result = self.call("patch", target, "--type=json", "--patch-file=/dev/stdin",
                           "-o", _UID, data=json.dumps(patch).encode())
        _require(result.decode() == uid, "Unexpected policy update target")

    def update_policy(self, policy):
        """Request projection refresh. Caller must verify observed revocation."""
        _require(isinstance(policy, dict) and policy, "Missing identity policy")
        raw = _encode(policy)
        self._patch("configmap/" + self._policy, "/data/policy.json", raw.decode())
        self._policy_digest = _sha(raw)
        self._patch(self._pod, "/metadata/annotations/" + _POLICY.replace("/", "~1"), self._policy_digest)
