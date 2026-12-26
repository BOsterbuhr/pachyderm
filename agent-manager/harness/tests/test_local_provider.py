"""The TLS leaf and password verifier stay inside the pilot."""
import base64
import json
from pathlib import Path
import tempfile
import unittest

from pach_harness import local_provider as provider


class ProviderTests(unittest.TestCase):
    def test_only_secret_contains_server_key_or_client_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            file = folder / "clients.json"
            file.write_text(json.dumps(dict(secret="client-canary", users=[])))
            file.chmod(0o600)
            (folder / "tls.key").write_text("server-key-canary")
            (folder / "ca.crt").write_text("public-leaf")
            secret, config, pvc, service, deployment = provider._resources(folder)
        self.assertTrue(secret["immutable"])
        self.assertEqual(config["data"], {"ca.crt": "public-leaf"})
        self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(service["spec"]["type"], "ClusterIP")
        settings = json.loads(base64.b64decode(secret["data"]["config.yaml"]))
        self.assertTrue(settings["enablePasswordDB"])
        self.assertEqual(settings["issuer"], provider.ISSUER)
        self.assertEqual(settings["staticClients"][0]["redirectURIs"], [provider.CALLBACK])
        self.assertNotIn("http", settings["web"])
        for canary in ("client-canary", "server-key-canary"):
            self.assertNotIn(canary, json.dumps([config, pvc, service, deployment]))
        pod = deployment["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertIn("@sha256:", pod["containers"][0]["image"])

    def test_patch_is_guarded_and_exposes_only_the_leaf(self):
        container = dict(name="pachd", image="docker.io/pachyderm/pachd:2.12.2", env=[])
        pod = dict(volumes=[], containers=[container])
        deployment = dict(metadata=dict(resourceVersion="123"), spec=dict(template=dict(spec=pod)))
        patch = provider._patch(deployment)
        self.assertEqual(patch[0], dict(op="test", path="/metadata/resourceVersion", value="123"))
        self.assertEqual(patch[1]["value"]["configMap"]["name"], provider.NAME)
        self.assertNotIn("secret", json.dumps(patch))
        self.assertNotIn("SSL_CERT_DIR", json.dumps(patch))
        self.assertEqual(patch[2]["value"]["subPath"], "ca.crt")
        self.assertEqual(patch[2]["value"]["mountPath"], "/etc/ssl/certs/pam-dex.crt")
        container["env"].append(dict(name="SSL_CERT_DIR"))
        with self.assertRaises(provider.Blocked):
            provider._patch(deployment)
