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
            "daemonsets": dict(items=[dict(metadata=dict(name="kindnet"))]),
            "pods": dict(items=[]), "networkpolicies": dict(items=[]),
            WORKLOADS: dict(items=[]), "rolebindings": dict(items=[]), "ingresses": dict(items=[]),
            "services": dict(items=[dict(metadata=dict(name="pachd"), spec=dict(type="ClusterIP"))]),
        }
        for node in ("desktop-worker", "desktop-worker2"):
            self.answers["node/" + node] = dict(metadata=dict(name=node, uid="uid-" + node,
                labels={"kubernetes.io/hostname": node}), status=READY)
        self.admit = lambda obj: None
        self.reverse = {}

    def __call__(self, verb, target, *args, namespace=SCOPE, body=None, timeout=60):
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
                body["status"] = dict(READY, podIP="10.42.0.8" if name.endswith("-receiver") else "10.42.0.7")
                body["spec"]["nodeName"] = body["spec"]["nodeSelector"]["kubernetes.io/hostname"]
                if self.injection:
                    body["spec"]["volumes"] = [dict(secret={"secretName": "unexpected"})]
            self.admit(body)
            return uid.encode()
        if verb == "exec":
            assert target.endswith("-sender") and args[-2] == "10.42.0.8"
            assert self.objects[target]["metadata"]["labels"][LABEL] == args[-1]
            for key in self.objects:
                if key.startswith("networkpolicy/"):
                    direction = key.split("-")[-1]
                    if self.objects[target]["spec"]["nodeName"] == "desktop-worker2" and direction in self.reverse:
                        return self.reverse[direction]
                    return getattr(self, direction)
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

    def test_cross_node_preflight_blocks_unavailable_or_unapproved_targets(self):
        self.assertEqual(self.invoke("--cross-node", code=1)["reason"], "cross_node_requires_network_probe")
        self.assertEqual(self.api.calls, [])
        second = self.api.answers["node/desktop-worker2"]
        for override in (dict(status={}), dict(spec=dict(unschedulable=True)),
                         dict(metadata=dict(second["metadata"], name="other")),
                         dict(metadata=dict(second["metadata"], uid="uid-desktop-worker"))):
            with self.subTest(override=override), patch.dict(second, override):
                self.invoke("--probe-network-policy", "--cross-node", code=1)
        with patch.object(isolation, "PYTHON_IMAGE", "python:latest"):
            self.invoke("--probe-network-policy", "--cross-node", code=1)
        self.api.answers["deployment/pachd"]["metadata"]["namespace"] = "wrong"
        self.invoke("--probe-network-policy", "--cross-node", code=1)
        self.assertFalse(self.api.created)

    def test_cross_node_runs_both_directions_with_controls_and_private_cleanup(self):
        report = self.invoke("--probe-network-policy", "--cross-node")
        network = report["network_policy"]
        self.assertEqual(network["scope"], "cross_node_test_pairs_only")
        self.assertEqual(network["cleanup"], "confirmed")
        self.assertEqual(len(network["directions"]), 2)
        nodes = ["desktop-worker", "desktop-worker2"]
        self.assertEqual(len(self.api.created), 8)
        for i, row in enumerate(network["directions"]):
            self.assertEqual([row["sender"], row["receiver"]], nodes if i == 0 else nodes[::-1])
            self.assertTrue(row["placement_verified"] and row["pod_credential_references_absent"])
            self.assertEqual(row["cleanup"], "confirmed")
            self.assertEqual(row["controls"], dict.fromkeys(
                ["baseline", "during_ingress", "after_ingress", "during_egress", "after_egress"], "verified"))
            for kind in ("ingress", "egress"):
                self.assertEqual(row[kind], "denial_observed")
                self.assertEqual(network[kind], "denial_observed")
            receiver, sender, ingress, egress = self.api.created[i * 4:i * 4 + 4]
            marker = sender["metadata"]["labels"][LABEL]
            self.assertNotIn(marker, json.dumps(report))
            for pod, role in ((sender, "sender"), (receiver, "receiver")):
                spec = pod["spec"]
                self.assertEqual(spec["nodeSelector"], {"kubernetes.io/hostname": row[role]})
                container, = spec["containers"]
                self.assertEqual(container["image"], isolation.PYTHON_IMAGE)
                self.assertEqual(container["imagePullPolicy"],
                                 "Never" if row[role] == nodes[0] else "IfNotPresent")
            self.assertEqual(ingress["spec"], isolation._policy("ingress", marker))
            self.assertEqual(egress["spec"], isolation._policy("egress", marker))
        self.assertNotIn("10.42.0.", json.dumps(report))
        self.assertFalse(self.api.objects)
        self.assertEqual(sum(c[0] == "exec" for c in self.api.calls), 20)
        self.assertEqual(sum(c[0] == "delete" for c in self.api.calls), 8)

    def test_reverse_path_can_fail_independently(self):
        self.api.reverse["egress"] = b"open open open"
        network = self.invoke("--probe-network-policy", "--cross-node")["network_policy"]
        self.assertEqual(network["egress"], "still_reachable")
        self.assertEqual(network["ingress"], "denial_observed")
        self.assertEqual([r["egress"] for r in network["directions"]], ["denial_observed", "still_reachable"])
        self.api.reverse["ingress"] = b"blocked blocked blocked"
        self.assertEqual(self.invoke("--probe-network-policy", "--cross-node", code=1)["reason"],
                         "positive_control_failed")
        self.assertFalse(self.api.objects)

    def test_injected_credentials_wrong_node_or_mutated_policy_fail_closed(self):
        for change in (dict(nodeName="desktop-worker"), dict(imagePullSecrets=[dict(name="private")]),
                       dict(automountServiceAccountToken=True), dict(serviceAccountName="worker")):
            def mutate(pod):
                if pod["kind"] == "Pod" and pod["spec"]["nodeName"] == "desktop-worker2":
                    pod["spec"].update(change)

            with self.subTest(change=change):
                self.api.admit = mutate
                self.invoke("--probe-network-policy", "--cross-node", code=1)
                self.assertFalse(self.api.objects)
                self.assertFalse(any(c[0] == "exec" for c in self.api.calls))

        def policy(obj):
            if obj["kind"] == "NetworkPolicy":
                obj["spec"]["policyTypes"] = []

        self.api.admit = policy
        self.assertEqual(self.invoke("--probe-network-policy", "--cross-node", code=1)["reason"],
                         "unexpected_probe_policy")
        self.assertFalse(self.api.objects)

    def test_receiver_allows_defaulted_probe_timings(self):
        def default(obj):
            if obj["metadata"]["name"].endswith("-receiver"):
                obj["spec"]["containers"][0]["readinessProbe"].update(
                    initialDelaySeconds=0, timeoutSeconds=1, successThreshold=1, failureThreshold=3)

        self.api.admit = default
        self.invoke("--probe-network-policy", "--cross-node")
        self.assertFalse(self.api.objects)

    def test_mutated_lifetime_or_probe_blocks_sampling_and_cleans_up(self):
        tcp = dict(tcpSocket=dict(port=8801), periodSeconds=1)
        for role, field, value in (
            ("sender", "activeDeadlineSeconds", None),
            ("receiver", "activeDeadlineSeconds", 3600),
            ("sender", "restartPolicy", "Always"),
            ("receiver", "restartPolicy", None),
            ("sender", "readinessProbe", tcp),
            ("receiver", "livenessProbe", tcp),
            ("sender", "startupProbe", dict(exec=dict(command=["true"]))),
            ("receiver", "readinessProbe", None),
            ("receiver", "readinessProbe", dict(exec=dict(command=["true"]), periodSeconds=1)),
            ("receiver", "readinessProbe", dict(tcp, httpGet=dict(port=8801))),
            ("receiver", "readinessProbe", dict(tcp, tcpSocket=dict(port=8801, host="127.0.0.1"))),
            ("receiver", "readinessProbe", dict(tcp, tcpSocket=dict(port=8802))),
            ("receiver", "readinessProbe", dict(tcp, timeoutSeconds=10)),
            ("receiver", "readinessProbe", dict(tcp, periodSeconds=10)),
        ):
            def mutate(obj):
                if obj["metadata"]["name"].endswith("-" + role):
                    target = obj["spec"]
                    if field.endswith("Probe"):
                        target = target["containers"][0]
                    if value is None:
                        del target[field]
                    else:
                        target[field] = value

            with self.subTest(role=role, field=field, value=value):
                self.api.admit = mutate
                self.invoke("--probe-network-policy", "--cross-node", code=1)
                self.assertFalse(self.api.objects)
                self.assertFalse(any(c[0] == "exec" for c in self.api.calls))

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
