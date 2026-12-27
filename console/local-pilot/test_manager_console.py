"""Fresh Console registration and rendering, without a Kubernetes connection."""
import base64
import importlib.util
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("console_setup", HERE / "prepare.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class Registration(unittest.TestCase):
    def setUp(self):
        self.root = Path("/synthetic/.runtime")
        self.cluster = Mock()
        self.cluster.call.side_effect = self.call
        self.created = {}
        self.mount = "pam-dex"
        self.occupied = None
        self.switched = None
        self.original = setup.resource("pam-dex", {
            "config.yaml": b'{"staticClients":[{"id":"pam-pachd"}]}',
            "tls.crt": b"synthetic",
        })
        self.installed = self.original.copy()
        self.enterContext(patch.object(setup.dispatch_demo, "PilotCluster", return_value=self.cluster))
        self.enterContext(patch.object(setup.local_provider, "_resources", return_value=iter([self.original])))
        self.release = self.enterContext(patch.object(setup.native_setup, "_deployment", return_value="pin"))
        self.admin = self.enterContext(patch.object(setup.native_pilot, "_admin", return_value=("cli", "pin", "op")))
        self.auth = self.enterContext(patch.object(setup.pach_auth, "_read", return_value=json.dumps(dict(
            issuer=setup.local_provider.ISSUER, client_id="pam-pachd", redirect_uri=setup.local_provider.CALLBACK,
            user_accessible_issuer_host=setup.local_provider.LOCAL, require_email_verified=True))))
        self.feed = self.enterContext(patch.object(setup.native_console, "_open_feed"))
        self.legacy = self.enterContext(patch.object(setup, "credentials"))

    def call(self, verb, name, *args, data=None):
        if verb == "get":
            if name == "secret/pam-dex":
                return json.dumps(self.installed)
            if name == "deploy/pam-dex":
                pod = dict(containers=[dict(image=setup.local_provider.IMAGE)],
                           volumes=[dict(name="config", secret=dict(secretName=self.mount))])
                return json.dumps(dict(metadata=dict(labels=setup.local_provider.LABELS, resourceVersion="5"),
                                       spec=dict(template=dict(spec=pod))))
            return name if name == self.occupied else ""
        if verb == "create":
            obj = json.loads(data)
            self.created[obj["metadata"]["name"]] = obj
        elif verb == "patch":
            self.assertEqual(name, "deployment/pam-dex")
            self.switched = json.loads(args[args.index("-p") + 1])
        else:
            self.assertEqual((verb, name), ("rollout", "status"))

    def test_new_console_uses_only_oauth_client(self):
        setup.prepare(self.root, manager_only=True)
        self.feed.assert_not_called()
        self.legacy.assert_not_called()
        self.release.assert_called_once_with(self.root)
        self.admin.assert_called_once_with(self.root)
        self.assertEqual(set(self.created), {"pam-console-envoy", "pam-console-dex", "pam-console-client"})
        gateway = self.created["pam-console-envoy"]["data"]["envoy.yaml"]
        self.assertEqual(gateway, (HERE / "envoy.yaml").read_text())
        self.assertTrue(all(obj["immutable"] for obj in self.created.values()))
        client = self.created["pam-console-client"]["data"]
        self.assertEqual(set(client), {"client"})
        dex = self.created["pam-console-dex"]["data"]
        self.assertEqual(dex["tls.crt"], self.original["data"]["tls.crt"])
        config = json.loads(base64.b64decode(dex["config.yaml"]))
        pachd, console = config["staticClients"]
        self.assertEqual(pachd, {"id": "pam-pachd", "trustedPeers": ["pam-console"]})
        self.assertEqual(console["id"], "pam-console")
        self.assertEqual(console["redirectURIs"], [setup.CALLBACK])
        self.assertEqual(console["secret"], base64.b64decode(client["client"]).decode())
        self.assertEqual([(op["op"], op["value"]) for op in self.switched],
                         [("test", "5"), ("test", "pam-dex"), ("replace", "pam-console-dex")])

    def test_wrong_cluster_or_issuer_stops_before_registration(self):
        self.release.return_value = "another"
        with self.assertRaisesRegex(setup.pach_auth.Blocked, "cluster_mismatch"):
            setup.prepare(self.root, manager_only=True)
        self.release.return_value = "pin"
        self.auth.return_value = "{}"
        with self.assertRaisesRegex(setup.pach_auth.Blocked, "issuer_config_mismatch"):
            setup.prepare(self.root, manager_only=True)
        self.cluster.call.assert_not_called()

    def test_modified_original_secret_is_rejected(self):
        self.installed["data"] = {}
        with self.assertRaisesRegex(setup.pach_auth.Blocked, "unexpected_original_provider"):
            setup.prepare(self.root, manager_only=True)
        self.assertFalse(self.created)
        self.assertIsNone(self.switched)

    def test_existing_console_or_changed_mount_blocks_creation(self):
        for occupied in ("secret,configmap,service,deploy", "deployment/console", "secret/pam-console-client",
                         "configmap/pam-console-envoy", "secret/pam-console-dex", None):
            with self.subTest(occupied=occupied):
                self.occupied = occupied
                self.mount = "pam-dex" if occupied else "other"
                with patch.object(setup.local_provider, "_resources", return_value=iter([self.original])), \
                        self.assertRaises(setup.pach_auth.Blocked):
                    setup.prepare(self.root, manager_only=True)
                self.assertFalse(self.created)
                self.assertIsNone(self.switched)

    def test_archived_review_still_requires_checkpoint_and_relay(self):
        self.legacy.return_value = (setup.resource("pam-console-client", {}), setup.resource("pam-console-relay", {}))
        setup.prepare(self.root)
        self.feed.assert_called_once_with(self.root, setup.PROJECT, host_step=False)
        self.legacy.assert_called_once()
        self.assertIn("pam-console-relay", self.created)
        self.admin.assert_not_called()

    def test_rollback_requires_console_mount_and_no_checkpoint(self):
        self.mount = "pam-console-dex"
        setup.prepare(self.root, rollback=True)
        self.feed.assert_not_called()
        self.assertFalse(self.created)
        self.assertEqual(self.switched[-1]["value"], "pam-dex")

    def test_rotation_still_uses_existing_checkpoint(self):
        with patch.object(setup, "renew") as renew:
            setup.prepare(self.root, rotate=True)
            renew.assert_called_once_with(self.cluster, self.root)
        self.feed.assert_called_once_with(self.root, setup.PROJECT, host_step=False)
        self.assertFalse(self.created)

    def test_cli_rejects_combining_install_with_recovery(self):
        for flag in ("--restore-dex", "--renew"):
            result = subprocess.run([sys.executable, "-B", "-S", str(HERE / "prepare.py"),
                                     "--runtime", str(self.root), "--manager-only", flag], capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"not allowed with argument", result.stderr)


class Manifest(unittest.TestCase):
    def test_manager_overlay_leaves_services_and_gateway_intact(self):
        parse = runpy.run_path(str(HERE.parents[1] / "agent-manager/ops/verify-chart.py"))["manifests"]
        source = parse((HERE / "pilot.yaml").read_bytes())
        rendered = parse(subprocess.check_output(["kubectl", "kustomize", str(HERE)]))
        self.assertEqual(len(rendered), 3)
        self.assertCountEqual([doc for doc in rendered if doc["kind"] == "Service"], source[:2])
        deployment, = [doc for doc in rendered if doc["kind"] == "Deployment"]
        pod = deployment["spec"]["template"]["spec"]
        console, gateway = pod["containers"]
        self.assertEqual(gateway, source[2]["spec"]["template"]["spec"]["containers"][2])
        self.assertEqual(console["name"], "console")
        self.assertEqual(console["image"], "pam-console:agents-live-1")
        self.assertEqual(console["imagePullPolicy"], "Never")
        self.assertEqual(console["readinessProbe"]["httpGet"], {"port": 3000, "path": "/health"})
        self.assertNotIn("exec", console["readinessProbe"])
        self.assertEqual({v["name"] for v in pod["volumes"]}, {"issuer", "scratch", "config"})
        self.assertEqual({v["name"] for v in console["volumeMounts"]}, {"issuer", "scratch"})
        env = {entry["name"]: entry for entry in console["env"]}
        self.assertFalse(any(k.startswith("PAM_REVIEW_") for k in env))
        self.assertEqual(env["REACT_APP_RUNTIME_AGENT_REVIEW"]["value"], "false")
        self.assertEqual(env["REACT_APP_RUNTIME_AGENTS"]["value"], "false")
        self.assertEqual(env["OAUTH_REDIRECT_URI"]["value"], setup.CALLBACK)
        self.assertEqual(env["OAUTH_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"],
                         {"name": "pam-console-client", "key": "client"})
