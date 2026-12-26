"""Validate local setup, cleanup and example credentials without a Kubernetes context."""
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pach_harness.dispatch_demo import PilotCluster, SCOPE, certificates, expect_denial
from pach_harness.dispatch_pach import DispatchClient
from pach_harness.live_pach import PachError, _encode


PROJECT = "pam-d-0123456789"
DEPLOYMENT = _encode({"metadata": {"annotations": {"meta.helm.sh/release-name": SCOPE}},
                      "status": {"readyReplicas": 1}})


class FixtureTests(unittest.TestCase):
    def test_only_the_dedicated_release_is_accepted(self):
        with patch.object(PilotCluster, "call", return_value=DEPLOYMENT) as call:
            with self.assertRaises(PachError):
                PilotCluster(Path("."), "default")
            call.assert_not_called()
            call.return_value = DEPLOYMENT.replace(SCOPE.encode(), b"other")
            with self.assertRaises(PachError):
                PilotCluster(Path("."), PROJECT)

    def test_preexisting_or_replaced_resources_survive(self):
        with patch.object(PilotCluster, "call", return_value=DEPLOYMENT) as call:
            cluster = PilotCluster(Path("."), PROJECT)
            call.side_effect = [b"own-uid", b"different-uid"]
            with self.assertRaisesRegex(PachError, "identity changed"), ExitStack() as cleanup:
                cluster.create(cleanup, "Service")
            self.assertFalse(any(c.args[0] == "delete" for c in call.call_args_list))
            call.side_effect = PachError("Already exists")
            with self.assertRaises(PachError), ExitStack() as cleanup:
                cluster.create(cleanup, "Secret")
            self.assertEqual(call.call_args.args[0], "create")

    def test_role_separation_and_mount_scope(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(PilotCluster, "call") as call:
            root = Path(tmp)
            pins = certificates(root, PROJECT)
            self.assertEqual(len(set(pins.values())), 3)
            DispatchClient(root / "manager")
            subprocess.run(["openssl", "verify", "-CAfile", "ca.crt", "service/tls.crt",
                            "worker/tls.crt", "manager/tls.crt"], check=True, capture_output=True, cwd=root)
            call.return_value = DEPLOYMENT
            cluster = PilotCluster(root, PROJECT)
            call.return_value = b"own-uid"
            with ExitStack() as cleanup:
                cluster.install(cleanup, root, pins)
            items = [json.loads(c.kwargs["data"]) for c in call.call_args_list if c.args[0] == "create"]
            private = [i for i in items if i["kind"] == "Secret"]
            self.assertEqual([i["metadata"]["name"] for i in private],
                             [PROJECT + "-service", PROJECT + "-worker"])
            for item in private:
                self.assertTrue(item["immutable"])
                self.assertEqual(set(item["data"]), {"ca.crt", "tls.crt", "tls.key"})
            pod = next(i["spec"] for i in items if i["kind"] == "Pod")
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertEqual([v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v],
                             [PROJECT + "-service"])
            self.assertEqual(sum(c.args[0] == "delete" for c in call.call_args_list), len(items))

    def test_longer_lifetime_only_for_isolated_console(self):
        project = "pam-tree-0123456789"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for role in ("worker", "manager"):
                with self.assertRaises(PachError):
                    certificates(root, project, console_proxy=True,
                                 principals={"proxy": ("synthetic", project, role)})
            certificates(root, project, console_proxy=True,
                         principals={"proxy": ("synthetic", project, "observer")})
            for cert in ("ca.crt", "service/tls.crt", "proxy/tls.crt"):
                subprocess.run(["openssl", "x509", "-checkend", "2419200", "-noout", "-in", cert],
                               cwd=root, check=True, capture_output=True)

    def test_scoped_identities(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in ["service", "../escape", "new\nsection", "-argument"]:
                with self.assertRaises(PachError):
                    certificates(root, PROJECT, principals={bad: ("acme", PROJECT, "worker")})
            self.assertEqual(list(root.iterdir()), [])
            pins = certificates(root, PROJECT, principals={"review": ("acme", PROJECT, "observer")})
            self.assertEqual(set(pins), {"service", "review"})
            cert = subprocess.check_output(["openssl", "x509", "-noout", "-text",
                                            "-in", "review/tls.crt"], cwd=root, text=True)
            self.assertIn(f"URI:spiffe://pam.local/acme/{PROJECT}/observer", cert)
            DispatchClient(root / "review")

    def test_completion_is_an_explicit_single_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            certificates(root, PROJECT)
            manager = DispatchClient(root / "manager")
        with patch("pach_harness.dispatch_pach.HTTPSConnection") as connection:
            reply = connection.return_value.getresponse.return_value
            reply.status = 200
            reply.read.return_value = b'{"state":"completed"}'
            self.assertEqual(manager("complete", {}), {"state": "completed"})
            with self.assertRaises(PachError):
                manager("complete/..", {})
            connection.return_value.request.assert_called_once_with(
                "POST", "/v1/complete", body=b"{}", headers={"Content-Type": "application/json"})

    def test_network_failure_is_not_a_denial(self):
        def unavailable(*args):
            raise PachError("outcome unknown")

        with self.assertRaises(PachError):
            expect_denial(unavailable, "claim", {}, 403)
        with self.assertRaises(RuntimeError):
            expect_denial(lambda *args: {}, "claim", {}, 403)
