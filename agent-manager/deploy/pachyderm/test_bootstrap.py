"""Offline tests against the public 2.12.2 release archive. See README.md."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
FILTER = str(ROOT / "external_storage.py")
SHA = "71d594560ef16cf839dcd2852342c752a006b06a98fef56c27fd785e19caf9e9"
DEPLOYMENT = "0123456789abcdef" * 2


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, capture_output=True, timeout=45, check=True).stdout


def documents(data):
    try:
        import yaml
    except ImportError:
        return json.loads(run("yq", "-s", ".", stdin=data))
    return list(yaml.safe_load_all(data))


@unittest.skipUnless(os.getenv("PACHYDERM_CHART"), "Set PACHYDERM_CHART to the 2.12.2 archive")
class Bootstrap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        chart = Path(os.environ["PACHYDERM_CHART"])
        if hashlib.sha256(chart.read_bytes()).hexdigest() != SHA:
            raise AssertionError("Unexpected archive digest")
        options = [str(chart), "-n", "data", "-f", str(ROOT / "values.yaml"),
                   "--set-string", "pachd.clusterDeploymentID=" + DEPLOYMENT]
        run("helm", "lint", "--strict", *options)
        run("helm", "install", "pachyderm", *options, "--dry-run=client", "--hide-notes",
            "--hide-secret", "--post-renderer", FILTER)
        cls.raw = run("helm", "template", "pachyderm", *options)
        rendered = run("helm", "template", "pachyderm", *options, "--post-renderer", FILTER)
        cls.resources = {(d["kind"], d["metadata"]["name"]): d for d in documents(rendered) if d}

    def test_storage_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "storage"
            self.assertEqual(run(FILTER, "--storage-files", str(target), stdin=self.raw), b"")
            files = {p.name: p.read_bytes() for p in target.iterdir()}
        self.assertEqual(files["AMAZON_BUCKET"], b"replace-with-dedicated-bucket")
        self.assertEqual(files["AMAZON_REGION"], files["AWS_REGION"])
        self.assertEqual(files["DISABLE_SSL"], b"false")
        self.assertEqual(files["NO_VERIFY_SSL"], b"false")
        self.assertFalse(any(k.endswith(("_ID", "_SECRET", "_TOKEN", "_KEY")) for k in files))
        self.assertEqual(len(files), 14)

    def test_filter_refuses_changed_or_sensitive_templates(self):
        for data in [b"", self.raw + self.raw, self.raw.replace(b"AMAZON_REGION:", b"OTHER:"),
                     self.raw.replace(b'AMAZON_ID: ""', b'AMAZON_ID: "eA=="')]:
            p = subprocess.run([FILTER], input=data, capture_output=True, timeout=10)
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(p.stdout, b"")
            self.assertNotIn(b"eA==", p.stderr)

    def test_private_services_and_persistent_storage(self):
        for (kind, name), obj in self.resources.items():
            self.assertNotIn(kind, ["Ingress", "ClusterRole", "ClusterRoleBinding", "Namespace"])
            self.assertNotIn("hostPath", json.dumps(obj))
            if kind == "Service":
                self.assertEqual(obj["spec"].get("type", "ClusterIP"), "ClusterIP")
        for name, port in [("pachyderm-proxy", 80), ("pachd", 30650), ("console", 4000)]:
            service = self.resources["Service", name]["spec"]
            self.assertIn(port, [p["port"] for p in service["ports"]])
        for name in ["postgres", "etcd"]:
            claim = self.resources["StatefulSet", name]["spec"]["volumeClaimTemplates"][0]["spec"]
            self.assertEqual(claim["accessModes"], ["ReadWriteOnce"])
            self.assertEqual(claim["resources"]["requests"]["storage"], "10Gi")

    def test_secret_and_issuer_contract(self):
        self.assertEqual({n for k, n in self.resources if k == "Secret"},
                         {"pachyderm-auth", "pachyderm-deployment-id-secret"})
        key = self.resources["Secret", "pachyderm-deployment-id-secret"]["data"]["CLUSTER_DEPLOYMENT_ID"]
        self.assertEqual(base64.b64decode(key).decode(), DEPLOYMENT)
        auth = self.resources["Secret", "pachyderm-auth"]["stringData"]
        self.assertEqual(set(auth), {"auth-config"})
        self.assertIn("issuer: https://pach.example.org/dex", auth["auth-config"])
        self.assertIn("require_email_verified: true", auth["auth-config"])
        refs = set()
        for kind, name in [("Deployment", "pachd"), ("Deployment", "console"), ("StatefulSet", "postgres")]:
            container = self.resources[kind, name]["spec"]["template"]["spec"]["containers"][0]
            env = {e["name"]: e.get("value") for e in container["env"]}
            for entry in container["env"]:
                ref = entry.get("valueFrom", {}).get("secretKeyRef")
                if ref:
                    refs.add((ref["name"], ref["key"]))
            if name == "pachd":
                self.assertEqual(env["ACTIVATE_AUTH"], "true")
                self.assertEqual(env["STORAGE_BACKEND"], "AMAZON")
                self.assertEqual(env["STORAGE_URL"], "s3://replace-with-dedicated-bucket")
                self.assertIn({"secretRef": {"name": "pachyderm-storage-secret"}}, container["envFrom"])
            if name == "console":
                self.assertIn("https://pach.example.org/oauth/callback/?inline=true", env.values())
        self.assertTrue({("pach-database", "postgresql-password"),
                         ("pach-database", "postgresql-postgres-password"),
                         ("pach-upstream", "upstream-idps"), ("pach-root", "root-token"),
                         ("pach-api-oauth", "pachd-oauth-client-secret"),
                         ("pach-console-oauth", "OAUTH_CLIENT_SECRET")} <= refs)


if __name__ == "__main__":
    unittest.main()
