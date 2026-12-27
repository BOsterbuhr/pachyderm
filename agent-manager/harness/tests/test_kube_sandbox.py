"""Exercise the real fixed programs against a synthetic projected mount and fake API."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pach_harness import kube_sandbox as kube

ENV = dict(PAM_PORTABLE="true", PAM_SANDBOX_DRIVER="kubernetes",
           PAM_SANDBOX_NAMESPACE="isolated", PAM_SANDBOX_RELEASE="demo",
           PAM_SANDBOX_SERVICE_ACCOUNT="demo-sandbox", PAM_SANDBOX_RUNTIME_CLASS="kata",
           PAM_SANDBOX_IMAGE="example.org/python@sha256:" + "f" * 64,
           PAM_MODEL_NAME="example/instruct")
TASK = dict(kind="statistics", attempt_id="a" * 32, message="[10,20,30]", inputs={},
            model="builtin", memory="", instructions="", budget=128)


def guest(command, packet, pod_uid):
    """Only the test's fixed guest runs with synthetic input. No cluster environment."""
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        (folder / "request").write_text(packet)
        source = command[-1].replace("'/input/request'", "'request'").replace("'/dev/termination-log'", "'reply'")
        result = subprocess.run([sys.executable, *command[1:-1], source], cwd=temp,
                                env={"POD_UID": pod_uid}, capture_output=True, timeout=10)
        assert not result.stdout and not result.stderr
        return (folder / "reply").read_text() if result.returncode == 0 else None


class Fake:
    def __init__(self):
        self.objects = {}
        self.pod = None
        self.calls = []
        self.lose = None
        self.alter = lambda pod: None
        self.reply = None
        self.deny_all = Mock()

    def call(self, method, resource, suffix="", body=None):
        self.calls.append((method, resource))
        if resource == "pods":
            if self.pod:
                assert self.objects["jobs"]["metadata"]["labels"][kube._NONCE] in suffix
            return dict(metadata={}, items=[deepcopy(self.pod)] if self.pod else [])
        if method == "GET":
            return deepcopy(self.objects.get(resource))
        if method == "DELETE":
            obj = self.objects.pop(resource)
            assert body["preconditions"] == dict(uid=obj["metadata"]["uid"])
            if resource == "jobs":
                self.pod = None
            return {}
        assert method == "POST" and resource not in self.objects
        created = deepcopy(body)
        meta = created["metadata"]
        meta.update(uid=str(uuid4()), namespace="isolated")
        self.objects[resource] = created
        if resource == "jobs":
            self.job = created
            self.pod = deepcopy(created["spec"]["template"])
            self.pod["metadata"].update(uid=str(uuid4()), ownerReferences=[
                dict(name=meta["name"], kind="Job", uid=meta["uid"], controller=True)])
            self.pod["status"] = dict(phase="Pending")
            self.alter(self.pod)
        else:
            self.config = created
            cmd = self.pod["spec"]["containers"][0]["command"]
            reply = self.reply if self.reply is not None else guest(
                cmd, created["data"]["request"], self.pod["metadata"]["uid"])
            self.pod["status"] = dict(phase="Succeeded" if reply else "Failed", containerStatuses=[
                dict(name="agent", restartCount=0, state=dict(terminated=dict(exitCode=0, message=reply)))])
        if resource == self.lose:
            raise TimeoutError("private diagnostic")
        return created


class KubernetesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.api = Fake()
        self.enterContext(patch.object(kube, "API", return_value=self.api))
        self.enterContext(patch.object(kube.time, "sleep", return_value=None))

    def test_each_data_agent_uses_dedicated_restricted_job_and_verified_disposal(self):
        cases = [("record", "雪" * 4000, {}), ("statistics", "[10,20,30]", {}),
                 ("profile", "[{}]", {}), ("quality", "[1,1]", {}), ("report", "x", {"summary": "findings"})]
        for kind, text, inputs in cases:
            with self.subTest(kind=kind):
                task = dict(TASK, kind=kind, message=text, inputs=inputs, attempt_id=uuid4().hex)
                answer = kube.invoke(task, Mock())
                if kind == "record":
                    self.assertEqual(answer["text"], text)
                elif kind == "statistics":
                    self.assertEqual(json.loads(answer["text"])["mean"], 20)
                elif kind == "quality":
                    self.assertEqual(json.loads(answer["text"])["duplicates"], 1)
                elif kind == "profile":
                    self.assertEqual(json.loads(answer["text"])["rows"], 1)
                else:
                    self.assertIn("findings", answer["text"])
                box = answer["sandbox"]
                self.assertTrue(kube.valid_receipt(box, task["attempt_id"]))
                self.assertFalse(kube.valid_receipt(box, uuid4().hex))
                for field, value in (("driver", "vm"), ("deleted", False), ("image", "other"),
                                     ("job_uid", box["sandbox_id"]), ("policy_sha256", "0" * 64)):
                    self.assertFalse(kube.valid_receipt(dict(box, **{field: value}), task["attempt_id"]))
                spec = self.api.job["spec"]
                self.assertEqual(spec["backoffLimit"], 0)
                self.assertGreater(spec["ttlSecondsAfterFinished"], 0)
                pod = spec["template"]["spec"]
                self.assertFalse(pod["automountServiceAccountToken"])
                self.assertEqual(pod["runtimeClassName"], "kata")
                self.assertEqual(pod["serviceAccountName"], "demo-sandbox")
                self.assertEqual(pod["containers"][0]["securityContext"]["capabilities"], {"drop": ["ALL"]})
                self.assertNotIn("secret", json.dumps(pod))
                self.assertTrue(self.api.config["immutable"])
                self.assertEqual(self.api.config["metadata"]["ownerReferences"][0]["uid"], box["job_uid"])
                self.assertEqual(self.api.objects, {})

    def test_model_requires_exact_guest_digest_and_disposal_before_inference(self):
        for kind in ("analyst", "planner", "reviewer"):
            task = dict(TASK, kind=kind, instructions="Calculate", memory="history",
                        inputs={"first": "SYNTHETIC-INPUT-42"}, model=ENV["PAM_MODEL_NAME"])
            def complete(messages, budget, check):
                self.assertEqual(self.api.objects, {})
                self.assertIn("history", messages[1]["content"])
                self.assertIn("SYNTHETIC-INPUT-42", messages[1]["content"])
                self.assertEqual(budget, 128)
                return dict(text="done", model=task["model"], input_tokens=25, output_tokens=2)
            with patch.object(kube.kube_model, "complete", complete):
                result = kube.invoke(task, Mock())
            self.assertEqual(result["text"], "done")
            self.assertEqual(result["input_tokens"], 25)
            self.assertNotIn("SYNTHETIC-INPUT-42", json.dumps(self.api.job))
            self.assertNotIn(task["model"], json.dumps(self.api.config))
        with patch.object(kube.kube_model, "complete") as complete:
            self.api.reply = sha256(b"tampered").hexdigest()
            with self.assertRaises(kube.AgentError):
                kube.invoke(task, Mock())
            complete.assert_not_called()

    def test_mutated_admission_never_releases_input(self):
        for mutation in (lambda pod: pod["spec"].update(hostNetwork=True),
                         lambda pod: pod["spec"].update(automountServiceAccountToken=True),
                         lambda pod: pod["spec"].update(volumes=[]),
                         lambda pod: pod["spec"]["containers"][0].update(envFrom=[{}]),
                         lambda pod: pod["spec"]["containers"][0].update(image="changed"),
                         lambda pod: pod["spec"]["containers"].append({}),
                         lambda pod: pod["metadata"]["ownerReferences"][0].update(uid=str(uuid4()))):
            self.api.alter = mutation
            with self.assertRaises(kube.AgentError):
                kube.invoke(TASK, Mock())
            self.assertNotIn(("POST", "configmaps"), self.api.calls)
            self.assertEqual(self.api.objects, {})

    def test_ambiguous_create_reconciles_by_nonce_and_does_not_replay(self):
        for lost in ("jobs", "configmaps"):
            self.api.lose = lost
            self.api.calls.clear()
            with self.assertRaises(kube.AgentError) as error:
                kube.invoke(TASK, Mock())
            self.assertNotIn("private", str(error.exception))
            self.assertEqual(self.api.objects, {})
            self.assertEqual(self.api.calls.count(("POST", lost)), 1)
            self.assertEqual(self.api.calls.count(("DELETE", lost)), 1)

    def test_cancellation_preserves_unowned_job_and_never_returns_receipt(self):
        def cancel():
            if "jobs" in self.api.objects:
                self.api.job["metadata"]["labels"][kube._NONCE] = "foreign"
                raise kube.AgentError("cancelled")
        with self.assertRaises(kube.AgentError):
            kube.invoke(TASK, cancel)
        self.assertIn("jobs", self.api.objects)
        self.assertNotIn(("DELETE", "jobs"), self.api.calls)
        self.assertNotIn(("POST", "configmaps"), self.api.calls)

    def test_cancel_after_release_deletes_job_and_input(self):
        def cancel():
            if "configmaps" in self.api.objects:
                raise kube.AgentError("cancelled")
        with self.assertRaisesRegex(kube.AgentError, "cancelled"):
            kube.invoke(TASK, cancel)
        self.assertEqual(self.api.objects, {})

    def test_cancellation_will_not_remove_replaced_input(self):
        def cancel():
            if "configmaps" in self.api.objects:
                self.api.config["metadata"]["uid"] = str(uuid4())
                raise kube.AgentError("cancelled")
        with self.assertRaises(kube.AgentError):
            kube.invoke(TASK, cancel)
        self.assertNotIn(("DELETE", "configmaps"), self.api.calls)
        self.assertEqual(self.api.objects.keys(), {"configmaps"})

    def test_guest_rejects_replacement_and_truncated_output(self):
        self.api.reply = "wrong"
        with self.assertRaises(kube.AgentError):
            kube.invoke(TASK, Mock())
        cmd = self.api.job["spec"]["template"]["spec"]["containers"][0]["command"]
        self.assertIsNone(guest(cmd, self.api.config["data"]["request"], str(uuid4())))
        self.assertEqual(self.api.objects, {})

    def test_no_fallback_when_image_unpinned_or_task_unsupported(self):
        for kind in ("shell", "python", "unknown"):
            with self.assertRaises(kube.AgentError):
                kube.invoke(dict(TASK, kind=kind), Mock())
        os.environ["PAM_SANDBOX_IMAGE"] = "python:latest"
        with self.assertRaises(kube.AgentError):
            kube.invoke(TASK, Mock())
        self.assertFalse(self.api.calls)


class ClusterApiTests(unittest.TestCase):
    def test_network_boundary_checks_all_policies(self):
        api = object.__new__(kube.API)
        deny = dict(metadata={}, spec=dict(podSelector={}, policyTypes=["Ingress", "Egress"]))
        api.call = Mock(return_value=dict(metadata={}, items=[deny]))
        api.deny_all()
        for extra in (dict(egress=[{}]), dict(ingress=[{}]), dict(podSelector={"matchLabels": {"x": "y"}}),
                      dict(policyTypes=["Ingress"])):
            api.call.return_value = dict(metadata={}, items=[deny, dict(metadata={}, spec={**deny["spec"], **extra})])
            with self.assertRaises(kube.AgentError):
                api.deny_all()
        api.call.return_value["items"] = []
        with self.assertRaises(kube.AgentError):
            api.deny_all()

    def test_scoped_https_rotating_token_and_distinct_namespace(self):
        with TemporaryDirectory() as home, patch.dict(os.environ, ENV), \
                patch.object(kube, "_SA", Path(home)), patch.object(kube.ssl, "create_default_context"), \
                patch.object(kube, "HTTPSConnection") as connect:
            folder = Path(home)
            (folder / "namespace").write_text("isolated")
            with self.assertRaises(kube.AgentError):
                kube.API(kube.Settings.load())
            (folder / "namespace").write_text("manager")
            api = kube.API(kube.Settings.load())
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"ok": true}'
            for value in ("first", "rotated"):
                (folder / "token").write_text(value)
                api.call("GET", "jobs", "/guest")
                _, url, _, headers = connect.return_value.request.call_args.args
                self.assertEqual(url, "/apis/batch/v1/namespaces/isolated/jobs/guest")
                self.assertEqual(headers["Authorization"], "Bearer " + value)
            response.status = 403
            with self.assertRaises(kube.AgentError):
                api.call("GET", "jobs", "/guest")
