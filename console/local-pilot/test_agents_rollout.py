"""Offline tests of the local Console deployment upgrade."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("agents_rollout", Path(__file__).with_name("agents-rollout.py"))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
from pach_harness.live_pach import PachError


def deployment():
    labels = {"app": "console", "pam": "local-console"}
    client = "pam-console-client-abcdef012345"
    env = [{"name": "OAUTH_CLIENT_SECRET", "valueFrom": {"secretKeyRef": {"name": client, "key": "client"}}}]
    pod = dict(
        automountServiceAccountToken=False, enableServiceLinks=False,
        nodeSelector={"kubernetes.io/hostname": "desktop-worker"},
        securityContext=dict(runAsNonRoot=True, runAsUser=1000, runAsGroup=1000, fsGroup=1000,
                             seccompProfile=dict(type="RuntimeDefault")),
        containers=[dict(name="console", image="pam-console:pilot-1", imagePullPolicy="Never", env=env),
                    dict(name="review"), dict(name="gateway")],
        volumes=[dict(name="client", secret=dict(secretName=client)),
                 dict(name="relay", secret=dict(secretName="pam-console-relay-abcdef012345")),
                 dict(name="config", configMap=dict(name="pam-console-envoy"))])
    return dict(metadata=dict(name="console", namespace=installer.SCOPE, labels=labels, resourceVersion="99"),
                spec=dict(replicas=1, template=dict(metadata=dict(labels=labels), spec=pod)))


IMAGES = ("pam-console:agents-1", "pam-studio:agents-1")
ROUTE = "/agent-studio/v1/ 18449"


class Rollout(unittest.TestCase):
    def test_upgrade_and_repeat(self):
        obj = deployment()
        pod = obj["spec"]["template"]["spec"]
        changes = installer._patch(obj, *IMAGES, ROUTE)
        self.assertEqual(changes[0], dict(op="test", path="/metadata/resourceVersion", value="99"))
        values = {c["path"]: c["value"] for c in changes[1:]}
        self.assertEqual(values["/spec/strategy"], {"type": "Recreate"})
        containers = values["/spec/template/spec/containers"]
        volumes = values["/spec/template/spec/volumes"]
        self.assertEqual(containers[0]["env"][:-1], pod["containers"][0]["env"])
        self.assertEqual(containers[0]["env"][-1], {"name": "REACT_APP_RUNTIME_AGENTS", "value": "true"})
        self.assertEqual(volumes[:2], pod["volumes"][:2])
        self.assertEqual(volumes[2]["configMap"]["name"], "pam-agents-envoy")
        studio, model = containers[-2:]
        self.assertEqual(studio["image"], IMAGES[1])
        self.assertIn(dict(name="chat-ingress", mountPath="/chat-ingress", readOnly=True), studio["volumeMounts"])
        self.assertTrue(all("chat-ingress" not in str(c) for c in containers if c["name"] != "studio"))
        self.assertEqual([m["mountPath"] for m in model["volumeMounts"]], ["/tmp"])
        self.assertEqual(model["resources"]["limits"]["memory"], "1152Mi")
        self.assertTrue(all(c["securityContext"]["readOnlyRootFilesystem"] for c in (studio, model)))
        obj["spec"]["template"]["metadata"]["annotations"] = values["/spec/template/metadata/annotations"]
        pod.update(containers=containers, volumes=volumes)
        self.assertEqual(installer._patch(obj, *IMAGES, ROUTE), changes)
        pod["volumes"] = [v for v in volumes if v["name"] != "chat-ingress"]
        self.assertEqual(installer._patch(obj, *IMAGES, ROUTE), changes)

    def test_reject_unexpected_target_or_privileges(self):
        for key, value in (("automountServiceAccountToken", True), ("hostNetwork", True),
                           ("nodeSelector", {"kubernetes.io/hostname": "other"})):
            obj = deployment()
            obj["spec"]["template"]["spec"][key] = value
            with self.subTest(key=key), self.assertRaises(PachError):
                installer._patch(obj, *IMAGES, ROUTE)
        obj = deployment()
        obj["metadata"]["namespace"] = "default"
        with self.assertRaises(PachError):
            installer._patch(obj, *IMAGES, ROUTE)

    def test_state_preserved_and_unrelated_resource_refused(self):
        cluster = Mock()
        cluster.call.return_value = b""
        claim, gateway = [o for verb, o in installer._resources(cluster, ROUTE) if verb == "create"]
        gateway["metadata"]["resourceVersion"] = "10"
        cluster.call.side_effect = [json.dumps(claim), json.dumps(gateway)]
        [(verb, changed)] = list(installer._resources(cluster, ROUTE + " updated"))
        self.assertEqual((verb, changed["metadata"]), ("replace", gateway["metadata"]))
        claim["metadata"]["labels"] = {"pam": "other"}
        cluster.call.side_effect = [json.dumps(claim)]
        with self.assertRaises(PachError):
            list(installer._resources(cluster, ROUTE))

    @patch("builtins.print")
    def test_preflight_and_apply(self, _output):
        for apply in (False, True):
            with patch.object(installer, "PilotCluster") as pilot, patch.object(Path, "read_text", return_value=ROUTE), \
                    patch.object(installer.native_pilot, "_admin", return_value=(None, None, None)), \
                    patch.object(installer.pach_auth, "_read") as auth:
                call = pilot.return_value.call
                auth.return_value = "user:reviewer@pam.local: [projectOwner]"
                with self.assertRaises(PachError):
                    installer.rollout(None, *IMAGES, apply)
                call.assert_not_called()
                auth.return_value = "user:reviewer@pam.local: [projectViewer]"
                call.side_effect = [b"local-agents", json.dumps(deployment()), b"", b""] + [b""] * 7
                installer.rollout(None, *IMAGES, apply)
                writes = [c.args for c in call.call_args_list if c.args[0] != "get"]
                self.assertEqual([w[0] for w in writes], ["create", "create", "patch"] +
                                 (["create", "create", "patch", "rollout"] if apply else []))
                self.assertEqual(["--dry-run=server" in w for w in writes], [True] * 3 + [False] * (len(writes) - 3))


if __name__ == "__main__":
    unittest.main()
