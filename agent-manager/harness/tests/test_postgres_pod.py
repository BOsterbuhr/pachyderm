"""Render the native dispatch pilot against an in-memory Kubernetes API only."""
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness.dispatch_demo import PilotCluster
from pach_harness.dispatch_pach import PYTHON_IMAGE, TENANT
from pach_harness.live_pach import PachError
from pach_harness.postgres_pod import PostgresCluster

if __package__:
    from .test_dispatch_volume import FakeAPI, LEDGER, PINS, POD, PROJECT
else:
    from test_dispatch_volume import FakeAPI, LEDGER, PINS, POD, PROJECT


class PodAPI(FakeAPI):
    replace = False
    running = True

    def __call__(self, verb, target, *flags, data=None):
        if verb == "wait" and target == "--for=condition=Ready":
            assert flags == (POD, "--timeout=90s")
            assert self.running
            self.events.append((verb, target))
            return b""
        result = super().__call__(verb, target, *flags, data=data)
        if verb == "create" and POD in self.objects:
            if self.replace:
                self.objects[POD]["metadata"]["uid"] = "other"
            state = {"running": {}} if self.running else {"terminated": {}}
            self.objects[POD]["status"] = dict(containerStatuses=[dict(name="dispatch", state=state)])
        return result


class PostgresPodTests(unittest.TestCase):
    def setUp(self):
        self.api = PodAPI()
        self.enterContext(patch.object(PilotCluster, "call", self.api))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for role in ("worker", "service"):
            (self.root / role).mkdir()
            for name in ("tls.key", "tls.crt", "ca.crt"):
                (self.root / role / name).write_bytes(b"placeholder")
        self.cluster = PostgresCluster(self.root, PROJECT)
        self.policy = dict(schema=1, principals=[
            dict(tenant=TENANT, project=PROJECT, role=role, sha256=pin)
            for role, pin in PINS.items()])
        self.stack = self.enterContext(ExitStack())
        self.driver = Mock()
        self.enterContext(patch.dict(sys.modules, {"pach_harness.postgres_config": self.driver}))

    def install(self):
        # Check the exact package layout without installing a database driver.
        with patch.object(Path, "read_text", lambda path, *args, **kw: path.name):
            return self.cluster.install(self.stack, self.root, PINS, ledger_id=LEDGER, policy=self.policy)

    def test_pod_stays_disposable_and_isolates_credentials(self):
        self.assertEqual(self.install(), self.api.objects[POD]["metadata"]["uid"])
        self.driver.deliver_driver.assert_called_once_with(self.cluster, self.root)
        self.assertEqual(self.api.objects["service/" + PROJECT]["spec"]["type"], "ClusterIP")
        spec = self.api.objects[POD]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertFalse(spec["enableServiceLinks"])
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(spec["nodeSelector"], {"kubernetes.io/hostname": "desktop-worker"})
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertTrue(all("persistentVolumeClaim" not in v and "hostPath" not in v
                            for v in spec["volumes"]))
        self.assertIn("emptyDir", volumes["data"])
        self.assertEqual([v["secret"]["secretName"] for v in spec["volumes"] if "secret" in v],
                         [PROJECT + "-service"])
        dispatch, database = spec["containers"]
        for container in (dispatch, database):
            self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
            self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
            self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
            self.assertIn("readinessProbe", container)
            subprocess.run([container["command"][0], "-n"], input=container["command"][-1],
                           text=True, check=True)
        self.assertEqual(dispatch["image"], PYTHON_IMAGE)
        self.assertEqual(dispatch["securityContext"]["runAsUser"], 65534)
        self.assertEqual(database["securityContext"]["runAsUser"], 1000)
        self.assertIn("@sha256:", database["image"])
        pg_mounts = {v["name"]: v for v in database["volumeMounts"]}
        self.assertEqual(set(pg_mounts), {"data", "socket", "migrations", "pg-tmp"})
        self.assertEqual(pg_mounts["pg-tmp"], dict(name="pg-tmp", mountPath="/tmp"))
        self.assertEqual(volumes["pg-tmp"]["emptyDir"], dict(medium="Memory", sizeLimit="8Mi"))
        mounts = {v["name"]: v for v in dispatch["volumeMounts"]}
        self.assertEqual(set(mounts), {"socket", "driver", "tls", "policy", "code"})
        self.assertTrue(mounts["socket"]["readOnly"])
        env = {v["name"]: v["value"] for v in dispatch["env"]}
        self.assertEqual(env["PAM_LEDGER_ID"], LEDGER)
        self.assertEqual(env["PAM_LEDGER_INIT"], "1")
        self.assertEqual(env["PAM_DISPATCH_BACKEND"], "postgres")
        self.assertEqual(env["PAM_PG_SOCKET"], "/socket")
        self.assertEqual(env["PAM_PG_USER"], "tenant_synthetic")
        self.assertEqual(env["PAM_TENANT"], TENANT)
        self.assertEqual(env["PAM_PROJECT"], PROJECT)
        self.assertEqual(env["PYTHONPATH"], "/driver")
        self.assertNotIn("PAM_MANAGER_SHA256", env)
        for marker in ("/socket/ready", "/driver/ready"):
            self.assertIn(marker, dispatch["command"][-1])
        self.assertIn("exec python3 -B -S -m pach_harness.dispatch_server", dispatch["command"][-1])
        sql = database["command"][-1]
        self.assertIn("listen_addresses= ", sql)
        self.assertIn("fsync=on", sql)
        self.assertIn("pam_tenant nobody tenant_synthetic", sql)
        self.assertIn("local pam_manager tenant_synthetic peer map=pam_tenant", sql)
        self.assertNotIn("trust", sql)
        self.assertLess(sql.index("INSERT INTO pam.tenants"), sql.index("touch /socket/ready"))
        self.stack.close()
        self.assertFalse(self.api.objects)

    def test_runtime_package_is_immutable(self):
        self.install()
        config = "configmap/" + PROJECT
        for suffix in ("", "-migrations", "-policy"):
            self.assertTrue(self.api.objects[config + suffix]["immutable"])
        self.assertEqual(set(self.api.objects[config]["data"]), {
            "__init__.py", "dispatch_store.py", "dispatch_server.py", "postgres_store.py",
            "postgres_dispatch.py", "postgres_config.py"})
        self.assertEqual(set(self.api.objects[config + "-migrations"]["data"]),
                         {"000_database.sql", "001_manager.sql", "002_delivery.sql", "dispatch.sql"})
        self.assertEqual(json.loads(self.api.objects[config + "-policy"]["data"]["policy.json"]),
                         self.policy)
        with self.assertRaises(PachError):
            self.install()

    def test_control_extension_is_opt_in_and_revision_pinned(self):
        revision = "a"*64
        with patch.object(Path, "read_text", lambda path, *args, **kw: path.name):
            self.cluster.install(self.stack, self.root, PINS, ledger_id=LEDGER, policy=self.policy,
                                 revision=revision)
        dispatch = self.api.objects[POD]["spec"]["containers"][0]
        self.assertIn(dict(name="PAM_CONTROL_REVISION", value=revision), dispatch["env"])
        config = "configmap/" + PROJECT
        self.assertIn("postgres_control.py", self.api.objects[config]["data"])
        self.assertIn("control.sql", self.api.objects[config + "-migrations"]["data"])

    def test_wrong_tenant_rejected_before_creating_resources(self):
        self.policy["principals"][0]["tenant"] = "peer"
        with self.assertRaises(PachError):
            self.install()
        self.assertFalse(self.api.objects)

    def test_transfer_error_cleans_up_before_readiness(self):
        self.driver.deliver_driver.side_effect = PachError("driver rejected")
        with self.assertRaises(PachError):
            self.install()
        self.assertNotIn(("wait", "--for=condition=Ready"), self.api.events)
        self.stack.close()
        self.assertFalse(self.api.objects)

    def test_terminated_pod_does_not_get_driver(self):
        self.api.running = False
        with self.assertRaises(PachError):
            self.install()
        self.driver.deliver_driver.assert_not_called()

    def test_replaced_pod_gets_neither_driver_nor_delete(self):
        self.api.replace = True
        with self.assertRaises(PachError):
            self.install()
        self.driver.deliver_driver.assert_not_called()
        with self.assertRaises(PachError):
            self.stack.close()
        self.assertEqual(list(self.api.objects), [POD])
