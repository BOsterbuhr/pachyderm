"""Offline isolation checks. No kubectl, port forwards or actual sockets."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from pach_harness import isolation_check as isolation


READY = dict(conditions=[dict(type="Ready", status="True")])
SCOPE = isolation.SCOPE
LABEL = isolation._LABEL
WORKLOADS = "deployments,statefulsets,daemonsets,replicationcontrollers"


class Kube:
    def __init__(self):
        self.calls = []
        self.created = []
        self.objects = {}
        self.address = b"https://kubernetes.docker.internal:6443"
        self.ingress = self.egress = b"open blocked open"
        self.after = b"open open open"
        self.injection = False
        self.answers = {
            "deployment/pachd": dict(spec=dict(template=dict(spec=dict(containers=[{}]))),
                metadata=dict(namespace=SCOPE, annotations={
                "meta.helm.sh/release-name": SCOPE, "meta.helm.sh/release-namespace": SCOPE})),
            "node/desktop-worker": dict(metadata=dict(labels={"kubernetes.io/hostname": "desktop-worker"}),
                                        status=READY),
            "daemonsets": dict(items=[dict(metadata=dict(name="kindnet"))]),
            "pods": dict(items=[]), "networkpolicies": dict(items=[]),
            WORKLOADS: dict(items=[]), "rolebindings": dict(items=[]), "ingresses": dict(items=[]),
            "services": dict(items=[dict(metadata=dict(name="pachd"), spec=dict(type="ClusterIP"))]),
        }

    def __call__(self, verb, target, *args, namespace=SCOPE, body=None):
        self.calls.append((verb, target, args, namespace))
        if verb == "config":
            return self.address
        if verb == "get":
            if target in self.objects:
                return json.dumps(self.objects[target]).encode()
            value = self.answers.get((namespace, target), self.answers.get(target))
            if value is None:
                assert "--ignore-not-found" in args
                return b""
            return json.dumps(value).encode()
        assert namespace == SCOPE
        if verb == "create":
            self.created.append(deepcopy(body))
            name = body["metadata"]["name"]
            key = body["kind"].lower() + "/" + name
            assert key not in self.objects
            self.objects[key] = body
            uid = body["metadata"]["uid"] = "uid-" + name
            if body["kind"] == "Pod":
                body["status"] = dict(READY, podIP="10.42.0.8")
                body["spec"]["nodeName"] = "desktop-worker"
                if self.injection:
                    body["spec"]["volumes"] = [dict(secret={"secretName": "unexpected"})]
            return uid.encode()
        if verb == "exec":
            assert target.endswith("-sender") and args[-2] == "10.42.0.8"
            assert self.objects[target]["metadata"]["labels"][LABEL] == args[-1]
            for key in self.objects:
                if key.startswith("networkpolicy/"):
                    return getattr(self, key.split("-")[-1])
            return self.after if len(self.created) > 2 else b"open open open"
        if verb == "delete":
            assert target == "--raw" and args[1:] == ("-f", "-")
            url = args[0]
            name = url.split("/")[-1]
            pod = "/pods/" in url
            prefix = "/api/v1" if pod else "/apis/networking.k8s.io/v1"
            kind = "pods" if pod else "networkpolicies"
            assert url == f"{prefix}/namespaces/{SCOPE}/{kind}/{name}"
            key = ("pod/" if pod else "networkpolicy/") + name
            assert body["preconditions"]["uid"] == self.objects[key]["metadata"]["uid"]
            del self.objects[key]
            return b""
        if verb == "wait":
            assert (args[0] in self.objects) == (target == "--for=condition=Ready")
            return b""
        raise AssertionError("Unexpected cluster action")


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.api = Kube()
        self.enterContext(patch.object(isolation.Pilot, "call", self.api))
        self.enterContext(patch.object(isolation.time, "sleep"))

    def invoke(self, *args, code=2):
        with redirect_stdout(io.StringIO()) as output:
            result = isolation.main(["--runtime", ".", *args])
        self.assertEqual(result, code, output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual(report["decision"], "hold")
        return report

    def test_defaults_only_read_and_do_not_qualify_cni_or_openshell(self):
        self.api.answers["networkpolicies"]["items"].append(dict(metadata={}))
        self.api.answers["pods"]["items"].append(dict(
            metadata={}, spec=dict(containers=[{}], volumes=[{"projected": {"sources": [{"serviceAccountToken": {}}]}}])))
        report = self.invoke()
        self.assertEqual(report["network_policy"]["provider_hints"], ["kindnet"])
        self.assertEqual(report["network_policy"]["ingress"], "not_tested")
        self.assertFalse(any(report["openshell_kubernetes"].values()))
        self.assertFalse(report["stage_authorized"] or report["production_authorized"])
        self.assertEqual(report["pods_with_projected_tokens"], 1)
        self.assertEqual(report["pods_without_explicit_automount_opt_out"], 1)
        self.assertTrue(all(c[0] in {"get", "config"} for c in self.api.calls))

    def test_exposure_report_counts_references_without_revealing_private_values(self):
        answers = self.api.answers
        answers["services"]["items"][0]["spec"]["type"] = "NodePort"
        answers["ingresses"]["items"].append({})
        answers["rolebindings"]["items"].append(dict(subjects=[dict(kind="Group", name="system:unauthenticated")]))
        template = answers["deployment/pachd"]["spec"]["template"]
        template["spec"]["containers"][0]["env"] = [
            dict(name="ACTIVATE_AUTH", value="true"),
            dict(name="DATABASE", valueFrom=dict(secretKeyRef=dict(name="private fixture")))]
        answers[WORKLOADS]["items"].append(dict(spec=dict(template=template)))
        answers["pods"]["items"].append(dict(metadata={}, spec=dict(hostNetwork=True, containers=[{}])))
        report = self.invoke()
        self.assertNotIn("private fixture", json.dumps(report))
        self.assertFalse(any(c[1].startswith("secret") for c in self.api.calls))
        exposure = report["pilot_exposure"]
        for key in ("services_with_external_endpoints", "ingresses", "pods_with_host_network_or_port",
                    "namespace_rolebindings_to_anonymous", "templates_without_explicit_automount_opt_out",
                    "templates_with_secret_references"):
            self.assertEqual(exposure[key], 1, key)
        self.assertTrue(exposure["auth_bootstrap_requested"])
        self.assertEqual(exposure["anonymous_whoami"], "not_tested")

    def test_anonymous_request_distinguishes_auth_inactive_from_rejection_and_unknown(self):
        with patch.object(isolation.pach_auth, "_read", return_value=None) as read:
            self.invoke()
            read.assert_not_called()
            exposure = self.invoke("--check-anonymous")["pilot_exposure"]
            read.assert_called_once_with(Path.cwd() / "bin/pachctl", "auth", "whoami")
            self.assertEqual(exposure["anonymous_whoami"], "rejected")
            self.assertFalse(exposure["direct_native_access_qualified"])
            read.side_effect = isolation.pach_auth.Blocked("auth_inactive")
            self.assertEqual(self.invoke("--check-anonymous")["pilot_exposure"]["anonymous_whoami"],
                             "auth_inactive")
            read.side_effect = isolation.pach_auth.Blocked("anonymous_check_failed")
            result = self.invoke("--check-anonymous", "--probe-network-policy", code=1)
            self.assertEqual(result["reason"], "anonymous_check_incomplete")
            self.assertFalse(self.api.created)

    def test_installed_controller_and_crd_do_not_establish_network_enforcement(self):
        self.api.answers["crd/" + isolation._CRD] = dict(spec=dict(versions=[dict(served=True)]),
            status=dict(conditions=[dict(type="Established", status="True")]))
        self.api.answers["namespace/agent-sandbox-system"] = dict(metadata={})
        self.api.answers["agent-sandbox-system", "pods"] = dict(items=[dict(metadata={},
            spec=dict(containers=[dict(image="registry.invalid/agent-sandbox-controller:v1")]),
            status=dict(READY, phase="Running"))])
        report = self.invoke()
        self.assertTrue(report["openshell_kubernetes"]["controller_ready"])
        self.assertTrue(report["openshell_kubernetes"]["sandbox_crd_established_and_served"])
        self.assertFalse(report["openshell_kubernetes"]["gateway_qualified"])
        self.assertEqual(report["network_policy"]["egress"], "not_tested")

    def test_positive_and_denied_fresh_connections_are_scoped_and_cleaned(self):
        network = self.invoke("--probe-network-policy")["network_policy"]
        self.assertEqual(network["ingress"], "denial_observed")
        self.assertEqual(network["egress"], "denial_observed")
        self.assertEqual(network["cleanup"], "confirmed")
        self.assertEqual(self.api.objects, {})
        listener, sender, ingress, egress = self.api.created
        for pod in (listener, sender):
            spec = pod["spec"]
            self.assertFalse(spec["automountServiceAccountToken"])
            self.assertFalse(spec.get("volumes"))
            container, = spec["containers"]
            self.assertEqual(container["image"], isolation.PYTHON_IMAGE)
            self.assertEqual(container["imagePullPolicy"], "Never")
            self.assertFalse(container.get("env"))
            compile(container["command"][5], "probe", "exec")
        compile(isolation._CONNECT, "probe", "exec")
        for policy, direction, pod in ((ingress, "ingress", listener), (egress, "egress", sender)):
            spec = policy["spec"]
            self.assertEqual(spec["podSelector"]["matchLabels"], pod["metadata"]["labels"])
            self.assertEqual(spec["policyTypes"], [direction.title()])
            self.assertEqual(spec[direction][0]["ports"], [dict(protocol="TCP", port=8801)])

    def test_policy_acceptance_and_successful_ingress_never_imply_egress_denial(self):
        self.api.egress = b"open open open"
        network = self.invoke("--probe-network-policy")["network_policy"]
        self.assertEqual(network["ingress"], "denial_observed")
        self.assertEqual(network["egress"], "still_reachable")
        self.assertEqual(self.api.objects, {})

    def test_failed_positive_control_or_restore_is_inconclusive(self):
        for field in ("ingress", "after"):
            with self.subTest(field=field):
                setattr(self.api, field, b"blocked blocked blocked")
                self.invoke("--probe-network-policy", code=1)
                self.assertEqual(self.api.objects, {})
                setattr(self.api, field, b"open blocked open")
                self.api.created.clear()

    def test_wrong_endpoint_release_or_existing_probe_never_mutates(self):
        self.api.address = b"https://example.invalid:6443"
        self.invoke("--probe-network-policy", code=1)
        self.api.address = b"https://127.0.0.1:6443"
        meta = self.api.answers["deployment/pachd"]["metadata"]
        meta["namespace"] = "other"
        self.invoke("--probe-network-policy", code=1)
        meta["namespace"] = SCOPE
        self.api.answers["networkpolicies"]["items"].append(dict(metadata=dict(labels={LABEL: "old"})))
        self.invoke("--probe-network-policy", code=1)
        self.assertFalse(self.api.created)

    def test_injected_volume_blocks_exec_and_cleanup_checks_uid(self):
        self.api.injection = True
        self.invoke("--probe-network-policy", code=1)
        self.assertFalse(any(c[0] == "exec" for c in self.api.calls))
        self.assertEqual(self.api.objects, {})
        probe = isolation.NetworkProbe(isolation.Pilot(Path(".")))
        target = "pod/fixture"
        probe.owned[target] = "old"
        self.api.objects[target] = dict(metadata=dict(uid="new", labels={LABEL: probe.marker}, namespace=SCOPE))
        with self.assertRaises(isolation.Hold):
            probe._remove(target)
        self.assertIn(target, self.api.objects)


class CommandTests(unittest.TestCase):
    def test_explicit_context_pilot_and_sanitized_cli_errors(self):
        result = subprocess.CompletedProcess([], 1, stdout=b"private data", stderr=b"private error")
        with patch.object(subprocess, "run", return_value=result) as run, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(isolation.main(["--runtime", "."]), 1)
        self.assertNotIn("private", out.getvalue())
        command = run.call_args.args[0]
        self.assertEqual(command[:7], [str(Path.cwd() / "bin/kubectl"), "--kubeconfig",
                                      str(Path.cwd() / "kube/config"), "--context", "docker-desktop",
                                      "--namespace", SCOPE])
