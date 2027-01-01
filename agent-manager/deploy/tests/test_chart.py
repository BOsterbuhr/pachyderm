"""Render the real Helm chart offline. Requires Helm 3 and PyYAML or Python yq."""
import json
from pathlib import Path
import subprocess
import unittest


CHART = Path(__file__).resolve().parents[1] / "helm/agent-manager"
DIGEST = "sha256:" + "b" * 64
DEFAULT = {"pachyderm": {"deploymentId": "fixture-42"}}
CHAT = {"endpoint": "https://chat.example.org:8443/v1/chat/completions",
        "model": "test/model-1", "existingSecret": "chat-identity"}


def render(values=DEFAULT):
    return subprocess.run(
        ["helm", "template", "alpha", str(CHART), "--namespace", "team", "-f", "-"],
        input=json.dumps(values), text=True, capture_output=True, timeout=25)


def objects(values=DEFAULT):
    proc = render(values)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    try:
        import yaml
    except ImportError:
        docs = json.loads(subprocess.check_output(["yq", "-s", "."], input=proc.stdout, text=True, timeout=10))
    else:
        docs = list(yaml.safe_load_all(proc.stdout))
    index = {(r["kind"], r["metadata"]["name"]): r for r in docs if r}
    if len(index) != len([r for r in docs if r]):
        raise AssertionError("ambiguous resources")
    return index


def env(container):
    return {e["name"]: e["value"] for e in container["env"]}


def pod(resources, name):
    return resources["Deployment", name]["spec"]["template"]["spec"]


def volumes(spec):
    return {v["name"]: v for v in spec["volumes"]}


class Chart(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = objects()

    def test_manager_and_worker_identities(self):
        self.assertNotIn("Secret", [key[0] for key in self.docs])
        service = self.docs["Service", "alpha"]["spec"]
        self.assertEqual(service["type"], "ClusterIP")
        self.assertEqual([entry["port"] for entry in service["ports"]], [8080, 8081, 8082])
        for name in ["alpha", "alpha-worker"]:
            deployment = self.docs["Deployment", name]["spec"]
            self.assertEqual((deployment["replicas"], deployment["strategy"]["type"]), (1, "Recreate"))
            spec = pod(self.docs, name)
            self.assertFalse(spec["enableServiceLinks"])
            self.assertNotIn("nodeSelector", spec)
            self.assertTrue(spec["securityContext"]["runAsNonRoot"])
            self.assertEqual(spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
            for app in spec["containers"]:
                security = app["securityContext"]
                self.assertFalse(security["allowPrivilegeEscalation"])
                self.assertTrue(security["readOnlyRootFilesystem"])
                self.assertEqual(security["capabilities"]["drop"], ["ALL"])
            self.assertTrue(all("hostPath" not in v for v in spec["volumes"]))
        manager = pod(self.docs, "alpha")
        worker = pod(self.docs, "alpha-worker")
        self.assertFalse(manager["automountServiceAccountToken"])
        self.assertTrue(worker["automountServiceAccountToken"])
        self.assertEqual(worker["serviceAccountName"], "alpha-worker")
        identity = volumes(manager)["manager-identity"]["secret"]
        self.assertEqual(identity["secretName"], "pam-manager")
        self.assertEqual({v["key"] for v in identity["items"]},
                         {"password", "pins", "config", "ca.crt", "tls.key", "tls.crt"})
        credential = volumes(worker)["worker-identity"]["secret"]
        self.assertEqual(credential["secretName"], "pam-worker")
        self.assertEqual({v["key"] for v in credential["items"]}, {"ca.crt", "tls.key", "tls.crt"})
        self.assertNotIn("model", volumes(worker))
        self.assertIn("/tmp/pam-worker-ready", worker["containers"][0]["readinessProbe"]["exec"]["command"][-1])
        self.assertEqual(env(manager["containers"][0])["PAM_PPS_NODE_SELECTOR"], "{}")

    def test_database_lifecycle(self):
        manager = pod(self.docs, "alpha")
        db = manager["containers"][1]
        self.assertEqual(db["name"], "postgres")
        self.assertIn("-h 127.0.0.1", db["args"][0])
        self.assertIn("PG_VERSION", db["args"][0])
        self.assertEqual({v["name"] for v in db["volumeMounts"]}, {"data", "postgres-password", "postgres-tmp"})
        self.assertEqual(volumes(manager)["postgres-password"]["secret"]["items"],
                         [{"key": "password", "path": "password"}])
        pvc = self.docs["PersistentVolumeClaim", "alpha"]
        self.assertEqual(pvc["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        self.assertNotIn("storageClassName", pvc["spec"])
        docs = objects(dict(DEFAULT, persistence={"storageClassName": "fast-ssd", "size": "15Gi"}))
        claim = docs["PersistentVolumeClaim", "alpha"]["spec"]
        self.assertEqual(claim["storageClassName"], "fast-ssd")
        self.assertEqual(claim["resources"]["requests"]["storage"], "15Gi")
        docs = objects(dict(DEFAULT, persistence={"existingClaim": "restored"}))
        self.assertNotIn(("PersistentVolumeClaim", "alpha"), docs)
        self.assertEqual(volumes(pod(docs, "alpha"))["data"]["persistentVolumeClaim"]["claimName"], "restored")

    def test_cross_namespace_sandbox_and_network_boundary(self):
        role = self.docs["Role", "alpha-worker"]
        binding = self.docs["RoleBinding", "alpha-worker"]
        self.assertEqual(role["metadata"]["namespace"], "pam-sandboxes")
        self.assertEqual(binding["metadata"]["namespace"], "pam-sandboxes")
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "alpha-worker",
                                                "namespace": "team"}])
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual({k: set(rule["verbs"]) for rule in role["rules"] for k in rule["resources"]},
                         {"pods": {"list"}, "jobs": {"get", "create", "delete"},
                          "networkpolicies": {"list"}, "configmaps": {"get", "create", "delete"}})
        self.assertFalse(self.docs["ServiceAccount", "alpha-sandbox"]["automountServiceAccountToken"])
        self.assertFalse(any(kind.startswith("ClusterRole") for kind, name in self.docs))
        policy = self.docs["NetworkPolicy", "alpha-sandbox"]
        self.assertEqual(policy["metadata"]["namespace"], "pam-sandboxes")
        self.assertEqual(policy["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
        self.assertEqual(policy["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        rules = self.docs["NetworkPolicy", "alpha"]["spec"]["ingress"]
        by_port = {r["ports"][0]["port"]: r["from"][0] for r in rules}
        self.assertEqual(set(by_port), {8080, 8081, 8082})
        for port, component in [(8080, "gateway"), (8082, "worker")]:
            match = by_port[port]["podSelector"]["matchLabels"]
            self.assertEqual(match["app.kubernetes.io/component"], component)
            self.assertEqual(match["app.kubernetes.io/instance"], "alpha")
        self.assertEqual(by_port[8081]["podSelector"]["matchLabels"]["pipelineProject"], "pam-chat")
        docs = objects(dict(DEFAULT, networkPolicy={"enabled": False}, gateway={"enabled": False}))
        self.assertNotIn(("NetworkPolicy", "alpha"), docs)
        self.assertIn(("NetworkPolicy", "alpha-sandbox"), docs)

    def test_custom_release_credentials_placement_and_registry(self):
        image = "registry.lan:5000/team/python@" + DIGEST
        docs = objects({
            "clusterDomain": "internal.lan",
            "image": {"repository": "registry.lan:5000/team/agent", "digest": DIGEST, "pullSecrets": ["pull"]},
            "manager": {"existingSecret": "controller", "nodeSelector": {"zone": "central"}},
            "worker": {"existingSecret": "broker", "tolerations": [{"key": "isolated", "operator": "Exists"}]},
            "sandbox": {"namespace": "guests", "image": image, "runtimeClassName": "kata", "pullSecrets": ["g-pull"]},
            "pachyderm": {"address": "grpcs://pachd.data.svc:30650", "namespace": "data",
                          "deploymentId": "release-id", "project": "reports"},
            "pps": {"nodeSelector": {"kubernetes.io/os": "linux"}, "image": image},
            "console": {"origin": "https://management.example.org", "reviewer": "user:reviewer@lab.org"},
            "model": {"name": "team/model-1", "endpoint": "https://models.lab.org:444/v1/chat/completions",
                      "existingSecret": "model-identity", "apiKeyKey": "token", "caKey": "chain.pem"}})
        manager, worker = pod(docs, "alpha"), pod(docs, "alpha-worker")
        self.assertEqual(manager["nodeSelector"], {"zone": "central"})
        self.assertEqual(worker["tolerations"][0]["key"], "isolated")
        for spec in (manager, worker):
            self.assertEqual(spec["imagePullSecrets"], [{"name": "pull"}])
            workload = spec["containers"][0]
            self.assertEqual(workload["image"], "registry.lan:5000/team/agent@" + DIGEST)
            settings = env(workload)
            self.assertEqual(settings["PAM_MANAGER_HOST"], "alpha.team.svc.internal.lan")
            self.assertEqual(settings["PAM_SANDBOX_DRIVER"], "kubernetes")
            self.assertEqual(settings["PAM_SANDBOX_NAMESPACE"], "guests")
            self.assertEqual(settings["PAM_SANDBOX_RUNTIME_CLASS"], "kata")
            self.assertEqual(settings["PAM_SANDBOX_SERVICE_ACCOUNT"], "alpha-sandbox")
            self.assertEqual(settings["PAM_SANDBOX_IMAGE"], image)
            self.assertEqual(settings["PAM_MODEL_NAME"], "team/model-1")
        self.assertEqual(docs["ServiceAccount", "alpha-sandbox"]["imagePullSecrets"], [{"name": "g-pull"}])
        self.assertEqual(volumes(manager)["manager-identity"]["secret"]["secretName"], "controller")
        self.assertEqual(volumes(worker)["worker-identity"]["secret"]["secretName"], "broker")
        self.assertNotIn("model", volumes(manager))
        self.assertEqual(volumes(worker)["model"]["secret"]["secretName"], "model-identity")
        mgr = env(manager["containers"][0])
        self.assertNotIn("PAM_MODEL_ENDPOINT", mgr)
        self.assertEqual(mgr["PAM_PPS_IMAGE"], image)
        self.assertEqual(json.loads(mgr["PAM_PPS_NODE_SELECTOR"]), {"kubernetes.io/os": "linux"})
        self.assertEqual(mgr["PAM_PROJECT"], "reports")
        self.assertEqual(mgr["PAM_DEPLOYMENT_ID"], "release-id")
        self.assertEqual(mgr["PAM_PACHD_ADDRESS"], "grpcs://pachd.data.svc:30650")
        self.assertEqual(mgr["PAM_REVIEWER"], "user:reviewer@lab.org")
        self.assertEqual(mgr["PAM_CONSOLE_ORIGIN"], "https://management.example.org")
        by_port = {r["ports"][0]["port"]: r["from"][0] for r in docs["NetworkPolicy", "alpha"]["spec"]["ingress"]}
        self.assertEqual(by_port[8081]["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"], "data")
        self.assertEqual(by_port[8081]["podSelector"]["matchLabels"]["pipelineProject"], "reports")

    def test_chat_execution_is_opt_in_and_projects_identity_only_into_manager(self):
        self.assertNotIn(("ServiceAccount", "alpha-chat"), self.docs)
        self.assertNotIn("chat-broker", volumes(pod(self.docs, "alpha")))
        docs = objects(dict(DEFAULT, chat={"sandbox": True}))
        manager = pod(docs, "alpha")
        app, db = manager["containers"]
        self.assertFalse(manager["automountServiceAccountToken"])
        self.assertEqual(manager["serviceAccountName"], "alpha-chat")
        self.assertFalse(docs["ServiceAccount", "alpha-chat"]["automountServiceAccountToken"])
        self.assertEqual(env(app)["PAM_CHAT_SANDBOX"], "kubernetes")
        self.assertNotIn("PAM_CHAT_SANDBOX", env(pod(docs, "alpha-worker")["containers"][0]))
        mount = {"name": "chat-broker", "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
                 "readOnly": True}
        self.assertIn(mount, app["volumeMounts"])
        self.assertNotIn(mount, db["volumeMounts"])
        projection = volumes(manager)["chat-broker"]["projected"]
        self.assertEqual(projection["defaultMode"], 0o440)
        token, ca, ns = projection["sources"]
        self.assertEqual(token["serviceAccountToken"], {"path": "token", "expirationSeconds": 3600})
        self.assertEqual(ca["configMap"]["name"], "kube-root-ca.crt")
        self.assertEqual(ns["downwardAPI"]["items"][0]["path"], "namespace")
        binding = docs["RoleBinding", "alpha-worker"]
        self.assertEqual(binding["metadata"]["namespace"], "pam-sandboxes")
        self.assertEqual(binding["subjects"][1], {"kind": "ServiceAccount", "namespace": "team",
                                                   "name": "alpha-chat"})
        self.assertEqual(docs["Role", "alpha-worker"], self.docs["Role", "alpha-worker"])
        self.assertNotEqual(render(dict(DEFAULT, chat={"sandbox": "yes"})).returncode, 0)

    def test_chat_secret_pins_endpoint_and_model_only_in_manager(self):
        self.assertNotIn("PAM_CHAT_", json.dumps(self.docs["Deployment", "alpha"]))
        self.assertNotIn("chat-credential", volumes(pod(self.docs, "alpha")))
        model = {"endpoint": "https://worker.example.org/chat/completions", "existingSecret": "inference"}
        for chat in (CHAT, dict(CHAT, apiKeyKey="token", caKey="chain.pem", structured=True)):
            with self.subTest(ca=chat.get("caKey")):
                docs = objects(dict(DEFAULT, chat=chat, model=model))
                manager = pod(docs, "alpha")
                app, db = manager["containers"]
                keys = [{"key": chat.get("apiKeyKey", "api-key"), "path": "api-key"}]
                expected = {"PAM_CHAT_PRIVATE_ENDPOINT": CHAT["endpoint"], "PAM_CHAT_SECRET_MODEL": CHAT["model"],
                            "PAM_CHAT_API_KEY_FILE": "/chat/api-key"}
                if chat.get("structured"):
                    expected["PAM_CHAT_STRUCTURED"] = "true"
                if "caKey" in chat:
                    expected["PAM_CHAT_CA_FILE"] = "/chat/ca.crt"
                    keys.append({"key": chat["caKey"], "path": "ca.crt"})
                self.assertEqual({k: v for k, v in env(app).items() if k.startswith("PAM_CHAT_")}, expected)
                self.assertEqual(volumes(manager)["chat-credential"]["secret"],
                                 {"secretName": CHAT["existingSecret"], "defaultMode": 0o440, "items": keys})
                self.assertIn({"name": "chat-credential", "mountPath": "/chat", "readOnly": True}, app["volumeMounts"])
                self.assertNotIn("chat-credential", json.dumps(db))
                self.assertEqual(volumes(pod(docs, "alpha-worker"))["model"]["secret"]["secretName"], "inference")
                for resource, obj in docs.items():
                    if resource != ("Deployment", "alpha"):
                        self.assertNotIn(CHAT["existingSecret"], json.dumps(obj))
                        self.assertNotIn("PAM_CHAT_", json.dumps(obj))

    def test_chat_rejects_partial_credentials_and_shared_or_invalid_destinations(self):
        cases = [
            {"chat": {"structured": True}},
            {"chat": {"endpoint": CHAT["endpoint"]}},
            {"chat": {"model": CHAT["model"]}},
            {"chat": {"existingSecret": CHAT["existingSecret"]}},
            {"chat": {"caKey": "ca.crt"}},
            {"chat": dict(CHAT, model="")}, {"chat": dict(CHAT, model="invalid model")},
            {"chat": dict(CHAT, apiKeyKey="")}, {"chat": dict(CHAT, caKey="api-key")},
            {"chat": dict(CHAT, apiKeyKey="..reserved")}, {"chat": dict(CHAT, apiKey="plaintext")},
            {"chat": dict(CHAT, endpoint="http://models.example.org/chat/completions")},
            {"chat": dict(CHAT, endpoint="https://models.example.org:65536/chat/completions")},
            {"chat": dict(CHAT, endpoint="https://models.example.org/v1/../chat/completions")},
            {"chat": dict(CHAT, endpoint="https://user@models.example.org/chat/completions")},
            {"chat": dict(CHAT, endpoint=CHAT["endpoint"] + "?key=invalid")},
            {"chat": dict(CHAT, existingSecret="pam-worker")},
            {"chat": dict(CHAT, existingSecret="pam-manager")},
            {"chat": CHAT, "image": {"pullSecrets": [CHAT["existingSecret"]]}},
            {"chat": CHAT, "gateway": {"ingress": {"tlsSecretName": CHAT["existingSecret"]}}},
            {"chat": CHAT, "model": {"existingSecret": CHAT["existingSecret"], "endpoint": CHAT["endpoint"]}},
        ]
        for overrides in cases:
            with self.subTest(settings=overrides):
                self.assertNotEqual(render({**DEFAULT, **overrides}).returncode, 0)

    def test_console_gateway_and_tls(self):
        values = dict(DEFAULT, console={"origin": "https://pam.example.org"},
                      gateway={"upstream": "http://proxy.data.svc:8088",
                               "ingress": {"enabled": True, "className": "edge", "tlsSecretName": "console-cert"}})
        docs = objects(values)
        ingress = docs["Ingress", "alpha-gateway"]["spec"]
        self.assertEqual(ingress["tls"], [{"hosts": ["pam.example.org"], "secretName": "console-cert"}])
        self.assertEqual(ingress["rules"][0]["host"], "pam.example.org")
        self.assertEqual(ingress["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"],
                         "alpha-gateway")
        spec = pod(docs, "alpha-gateway")
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertFalse(any("secret" in v for v in spec["volumes"]))
        conf = docs["ConfigMap", "alpha-gateway"]["data"]["nginx.conf"]
        for text in ("proxy_pass http://alpha:8080;", "proxy_pass http://proxy.data.svc:8088;",
                     "proxy_set_header authn-token $http_authn_token;", "proxy_set_header Host pam.example.org;",
                     "proxy_set_header X-Forwarded-Proto https;", "/manager/launch.js"):
            self.assertIn(text, conf)
        self.assertNotIn("8081", conf)
        self.assertNotIn("8082", conf)
        def checksum(resources):
            meta = resources["Deployment", "alpha-gateway"]["spec"]["template"]["metadata"]
            return meta["annotations"]["checksum/gateway"]
        self.assertNotEqual(checksum(docs), checksum(self.docs))
        docs = objects(dict(DEFAULT, gateway={"enabled": False}))
        self.assertFalse(any(name == "alpha-gateway" for _, name in docs))

    def test_invalid_configuration_is_rejected(self):
        cases = [
            {"pachyderm": {"deploymentId": ""}},
            {"pachyderm": {"deploymentId": "demo", "project": "x" * 18}},
            {"pachyderm": {"deploymentId": "demo", "address": "http://invalid"}},
            {"pachyderm": {"deploymentId": "demo", "namespace": "pam-sandboxes"}},
            {"sandbox": {"namespace": "team"}}, {"sandbox": {"namespace": "default"}},
            {"sandbox": {"image": "python:latest"}}, {"pps": {"image": "example/python:3.12"}},
            {"pps": {"nodeSelector": {"gpu": True}}}, {"manager": {"existingSecret": "pam-worker"}},
            {"model": {"endpoint": "http://external/v1/chat/completions"}},
            {"model": {"endpoint": "https://user:pass@example.org/chat/completions"}},
            {"model": {"endpoint": "https://example.org:99999/chat/completions"}},
            {"model": {"endpoint": "https://example.org/chat/completions", "existingSecret": "pam-worker"}},
            {"model": {"apiKey": "synthetic-invalid-setting"}},
            {"postgres": {"password": "synthetic-invalid-setting"}},
            {"console": {"origin": "http://outside.example.org"}},
            {"console": {"origin": "https://example.org:443"}},
            {"console": {"origin": "https://example.org/path"}},
            {"console": {"origin": "https://a..b"}},
            {"gateway": {"ingress": {"enabled": True}}},
            {"gateway": {"upstream": "http://example.org:80/extra"}},
        ]
        for overrides in cases:
            with self.subTest(settings=overrides):
                self.assertNotEqual(render({**DEFAULT, **overrides}).returncode, 0)
