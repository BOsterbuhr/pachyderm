"""Exercise the retained dispatch claim with an in-memory Kubernetes API only."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.dispatch_demo import PilotCluster
from pach_harness.dispatch_pach import PYTHON_IMAGE, SCOPE
from pach_harness.dispatch_volume import PersistentCluster
from pach_harness.live_pach import PachError, _encode, _require

PROJECT = "pam-d-0ab2345678"
POD = "pod/" + PROJECT
PVC = "pvc/" + PROJECT + "-ledger"
POLICY = "configmap/" + PROJECT + "-policy"
LEDGER = "c" * 32
PINS = {"manager": "a" * 64, "worker": "b" * 64}
RULES = {"principals": [{"tenant": "one"}, {"tenant": "two"}]}


class FakeAPI:
    """Default StorageClass waits for a consumer. Deletes finish only on wait."""

    def __init__(self):
        self.objects = {}
        self.events = []
        self.fail_ready = False

    def __call__(self, verb, target, *flags, data=None):
        self.events.append((verb, target))
        if verb == "get":
            if target == "deployment/pachd":
                return _encode(dict(metadata={"annotations": {"meta.helm.sh/release-name": SCOPE}},
                                    status={"readyReplicas": 1}))
            if flags == ("-o", "json"):
                return _encode(self.objects[target])
            return self.objects.get(target, {}).get("metadata", {}).get("uid", "").encode()
        if verb == "create":
            obj = json.loads(data)
            kind = obj["kind"].lower()
            if kind == "persistentvolumeclaim":
                kind = "pvc"
                obj["status"] = {"phase": "Pending"}
            key = kind + "/" + obj["metadata"]["name"]
            _require(key not in self.objects, "Already exists")
            obj["metadata"]["uid"] = f"uid-{len(self.events)}"
            self.objects[key] = obj
            return obj["metadata"]["uid"].encode()
        if verb == "delete":
            uri, file_flag, stdin = flags
            assert (target, file_flag, stdin) == ("--raw", "-f", "-")
            prefix = f"/api/v1/namespaces/{SCOPE}/"
            assert uri.startswith(prefix)
            resource, name = uri[len(prefix):].split("/")
            key = resource.removesuffix("s") + "/" + name
            assert key != PVC
            meta = self.objects[key]["metadata"]
            _require(json.loads(data)["preconditions"]["uid"] == meta["uid"], "Delete conflict")
            meta["deletionTimestamp"] = "pending"
            return b""
        if verb == "wait":
            if target == "--for=delete":
                assert self.objects[flags[0]]["metadata"]["deletionTimestamp"]
                del self.objects[flags[0]]
            else:
                assert target == "--for=condition=Ready" and flags[0] == POD
                _require(not self.fail_ready, "Ready timeout")
                self.objects[PVC]["status"]["phase"] = "Bound"
                self.objects[PVC]["spec"]["volumeName"] = "pilot-volume"
            return b""
        if verb == "patch":
            assert "--type=json" in flags and "--patch-file=/dev/stdin" in flags
            obj = self.objects[target]
            test, change = json.loads(data)
            uid = obj["metadata"]["uid"]
            _require(test == dict(op="test", path="/metadata/uid", value=uid), "Patch conflict")
            keys = change["path"].split("/")[1:]
            for key in keys[:-1]:
                obj = obj[key]
            key = keys[-1].replace("~1", "/")
            assert change["op"] == "replace" and key in obj
            obj[key] = change["value"]
            return uid.encode()
        raise AssertionError("Unexpected cluster command")


class PersistentClusterTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.enterContext(patch.object(PilotCluster, "call", self.api))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for role in ("worker", "service"):
            (self.root / role).mkdir()
            for name in ("tls.key", "tls.crt", "ca.crt"):
                (self.root / role / name).write_bytes(b"synthetic fixture")
        self.cluster = PersistentCluster(self.root, PROJECT)
        self.cleanup_stack = self.enterContext(ExitStack())

    def install(self):
        return self.cluster.install(self.cleanup_stack, self.root, PINS, ledger_id=LEDGER, policy=RULES)

    def test_initial_pod_uses_only_service_credentials_and_keeps_hardening(self):
        uid = self.install()
        objects = self.api.objects
        self.assertEqual(uid, objects[POD]["metadata"]["uid"])
        self.assertEqual(self.cluster.pvc_uid, objects[PVC]["metadata"]["uid"])
        spec = objects[PVC]["spec"]
        self.assertNotIn("storageClassName", spec)
        self.assertEqual(spec["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(spec["resources"]["requests"], {"storage": "128Mi"})
        code = objects["configmap/" + PROJECT]
        self.assertTrue(code["immutable"])
        self.assertEqual(set(code["data"]), {"__init__.py", "dispatch_store.py", "dispatch_server.py"})
        self.assertEqual(code["data"]["__init__.py"], "")
        self.assertEqual(objects["service/" + PROJECT]["spec"]["type"], "ClusterIP")
        pod = objects[POD]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "desktop-worker"})
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
        volumes = {v["name"]: v for v in pod["volumes"]}
        self.assertEqual(volumes["data"]["persistentVolumeClaim"]["claimName"], PROJECT + "-ledger")
        self.assertEqual([v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v],
                         [PROJECT + "-service"])
        projection = volumes["policy"]["projected"]["sources"][0]["configMap"]
        self.assertEqual(projection["name"], PROJECT + "-policy")
        container, = pod["containers"]
        self.assertEqual(container["image"], PYTHON_IMAGE)
        self.assertEqual(container["securityContext"], dict(readOnlyRootFilesystem=True,
                         allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])))
        self.assertIn(dict(name="policy", mountPath="/etc/pam", readOnly=True), container["volumeMounts"])
        self.assertEqual({e["name"]: e["value"] for e in container["env"]}, dict(
            PAM_LEDGER_INIT="1", PAM_LEDGER_ID=LEDGER, PAM_IDENTITY_POLICY="/etc/pam/policy.json"))
        self.assertEqual(json.loads(objects[POLICY]["data"]["policy.json"]), RULES)

    def test_restart_and_policy_rotation_keep_only_the_claim_after_exit(self):
        first = self.install()
        before = deepcopy(self.api.objects)
        denied = {"principals": []}
        self.cluster.update_policy(denied)
        current = self.api.objects
        self.assertNotEqual(before[POD]["metadata"]["annotations"], current[POD]["metadata"]["annotations"])
        self.assertEqual(json.loads(current[POLICY]["data"]["policy.json"]), denied)
        second = self.cluster.restart(self.cleanup_stack)
        self.assertNotEqual(first, second)
        self.assertEqual(second, current[POD]["metadata"]["uid"])
        self.assertIn(dict(name="PAM_LEDGER_INIT", value="0"), current[POD]["spec"]["containers"][0]["env"])
        for key in current.keys() - {POD, POLICY}:
            self.assertEqual(current[key], before[key])
        self.assertNotEqual(second, self.cluster.restart(self.cleanup_stack))
        self.cleanup_stack.close()
        self.assertEqual(current, {PVC: before[PVC]})

    def test_restore_requires_existing_bound_ledger_and_fresh_credentials(self):
        first = self.install()
        uid = self.cluster.pvc_uid
        old = self.api.objects["secret/" + PROJECT + "-service"]
        self.cleanup_stack.close()
        (self.root / "service/tls.crt").write_bytes(b"fresh fixture")
        for ledger_id, pvc_uid in ((LEDGER, ""), (LEDGER, "foreign"), ("other", uid)):
            with self.assertRaises(PachError):
                PersistentCluster(self.root, PROJECT).restore(
                    self.cleanup_stack, self.root, PINS, ledger_id=ledger_id, policy=RULES, pvc_uid=pvc_uid)
            self.assertEqual(set(self.api.objects), {PVC})
        restored = PersistentCluster(self.root, PROJECT)
        second = restored.restore(self.cleanup_stack, self.root, PINS, ledger_id=LEDGER,
                                  policy=RULES, pvc_uid=uid)
        self.assertNotEqual(first, second)
        self.assertEqual(restored.pvc_uid, uid)
        self.assertNotEqual(old["data"], self.api.objects["secret/" + PROJECT + "-service"]["data"])
        env = self.api.objects[POD]["spec"]["containers"][0]["env"]
        self.assertIn(dict(name="PAM_LEDGER_INIT", value="0"), env)

    def test_changed_claim_or_pod_never_gets_deleted_by_restart(self):
        self.install()
        for obj in (self.api.objects[PVC], self.api.objects[POD]):
            uid = obj["metadata"]["uid"]
            obj["metadata"]["uid"] = "other"
            with self.assertRaises(PachError):
                self.cluster.restart(self.cleanup_stack)
            self.assertNotIn(("delete", "--raw"), self.api.events)
            obj["metadata"]["uid"] = uid
        self.api.objects[PVC]["spec"]["volumeName"] = "wrong-volume"
        with self.assertRaises(PachError):
            self.cluster.restart(self.cleanup_stack)
        self.assertNotIn(("delete", "--raw"), self.api.events)

    def test_replaced_policy_rejects_update_and_survives_cleanup(self):
        self.install()
        self.api.objects[POLICY]["metadata"]["uid"] = "replacement"
        with self.assertRaises(PachError):
            self.cluster.update_policy({"principals": []})
        with self.assertRaises(PachError):
            self.cleanup_stack.close()
        self.assertEqual(set(self.api.objects), {PVC, POLICY})
        self.assertEqual(json.loads(self.api.objects[POLICY]["data"]["policy.json"]), RULES)

    def test_readiness_timeout_still_retains_volume_and_never_adopts_it(self):
        self.api.fail_ready = True
        with self.assertRaisesRegex(PachError, "Ready timeout"):
            self.install()
        self.cleanup_stack.close()
        self.assertEqual(set(self.api.objects), {PVC})
        with self.assertRaisesRegex(PachError, "volume unavailable"):
            PersistentCluster(self.root, PROJECT).restore(
                self.cleanup_stack, self.root, PINS, ledger_id=LEDGER,
                policy=RULES, pvc_uid=self.cluster.pvc_uid)
        with self.assertRaisesRegex(PachError, "Already exists"):
            PersistentCluster(self.root, PROJECT).install(
                self.cleanup_stack, self.root, PINS, ledger_id=LEDGER, policy=RULES)
