"""Offline portable Manager checks. No external cluster or publisher is used."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pach_harness import platform_http as http, platform_model as model
from pach_harness import platform_pps as native, platform_service as service
from pach_harness.chat_pps import ChatPPS, PipelineError
from pach_harness.platform_config import Settings
from test_chat_pps import PROJECT, TID
from test_platform_pps import ManagedPachctl, PACKET, RESULT
from test_platform_service import FakeJournal, receipt


ENV = {
    "PAM_PORTABLE": "true", "PAM_PROJECT": "analytics", "PAM_REVIEWER": "user:analyst@example.org",
    "PAM_CONSOLE_ORIGIN": "https://console.example.org", "PAM_SANDBOX_DRIVER": "kubernetes",
    "PAM_MANAGER_HOST": "reg-manager.reports.svc.domain", "PAM_PPS_IMAGE": "registry.local:5000/python@sha256:" + "a" * 64,
    "PAM_PACHD_ADDRESS": "grpcs://pachd.processing.svc.domain:30650", "PAM_DEPLOYMENT_ID": "cluster-id",
    "PAM_MODEL_NAME": "provider/assistant:8b",
}
SETTINGS = Settings.load(ENV)


def profile():
    return dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=dict(
        pachd_address=SETTINGS.address, cluster_deployment_id=SETTINGS.deployment,
        project=SETTINGS.project, session_token=TID))))


class ConfigTests(unittest.TestCase):
    def test_environment_is_opt_in_and_validated(self):
        self.assertEqual(Settings.load({}), Settings())
        self.assertEqual(Settings.load(dict(ENV, PAM_PORTABLE="false")), Settings())
        self.assertEqual(Settings.load(dict(ENV, PAM_CONSOLE_ORIGIN="http://127.0.0.1:9090")).origin,
                         "http://127.0.0.1:9090")
        for key, bad in [
            ("PORTABLE", "yes"), ("PROJECT", "-foo"), ("PROJECT", "a" * 18),
            ("REVIEWER", "robot:test"), ("REVIEWER", "user:a@x</script>"),
            ("CONSOLE_ORIGIN", "http://console.local"), ("CONSOLE_ORIGIN", "https://site/x"),
            ("CONSOLE_ORIGIN", "https://user@site"), ("CONSOLE_ORIGIN", "https://host:443"),
            ("PPS_NODE_SELECTOR", "[]"), ("PPS_NODE_SELECTOR", '{"a":5}'),
            ("PPS_NODE_SELECTOR", '{"a":"x","a":"y"}'), ("PPS_NODE_SELECTOR", '{"a/b/c":"x"}'),
            ("PPS_IMAGE", "python:latest"), ("MANAGER_HOST", 'evil"host'), ("DEPLOYMENT_ID", ""),
            ("PACHD_ADDRESS", "grpc://host:90000"), ("PACHD_ADDRESS", "https://evil:5000"),
            ("MODEL_NAME", "builtin"), ("MODEL_NAME", "line\nbreak"), ("SANDBOX_DRIVER", "host"),
        ]:
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                Settings.load({**ENV, "PAM_" + key: bad})

    def test_longest_project_and_agent_fit_pps_controller_name(self):
        settings = Settings.load(dict(ENV, PAM_PROJECT="a" * 17))
        pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"), project=settings.project)
        with patch.object(native, "CONFIG", settings):
            deploy = native.Deployment(pps, "a" * 24, 999999999)
        self.assertEqual(len(f"{settings.project}-{deploy.name}-v99"), 63)

    def test_browser_and_api_only_publish_public_settings(self):
        with patch.object(http, "CONFIG", SETTINGS):
            handler = Mock(path="/manager/config.js", server=Mock(server_port=8080))
            http.Handler.do_GET(handler)
            code, script, mime = handler.send.call_args.args
            self.assertEqual((code, mime), (200, "text/javascript"))
            config = json.loads(script.decode().removeprefix("window.PAM_CONFIG = ").removesuffix(";\n"))
            self.assertEqual(config, dict(project=SETTINGS.project, origin=SETTINGS.origin, model=SETTINGS.model,
                                          reviewer=SETTINGS.reviewer, driver="kubernetes"))
        with patch.object(service, "CONFIG", SETTINGS), patch.object(model, "CONFIG", SETTINGS):
            manager = service.Manager(FakeJournal(), None)
            self.addCleanup(manager.pool.shutdown)
            answer = manager.api(model.CLIENT, "state", {})
            self.assertEqual(answer["console"], SETTINGS.origin + "/manager/")
            self.assertEqual(answer["models"][1]["id"], SETTINGS.model)
            self.assertEqual({r["model"] for r in answer["agents"]}, {SETTINGS.model, "builtin"})

    def test_process_startup_only_manager_imports_manager_settings(self):
        # Kubernetes workers never receive publisher or reviewer settings.
        worker = "from pach_harness import platform_client, platform_worker"
        subprocess.run([sys.executable, "-B", "-S", "-c", worker], env=dict(os.environ, PAM_PORTABLE="true"),
                       check=True)
        script = ("from pach_harness import platform_model as model, platform_http as http; "
                  "assert model.HUMAN == http.HUMAN == 'user:analyst@example.org'; "
                  "assert 'local Llama' not in str(model.seed())")
        subprocess.run([sys.executable, "-B", "-S", "-c", script], env=dict(os.environ, **ENV), check=True)

    def test_publisher_rejects_wrong_target_or_unrelated_credentials(self):
        self.assertEqual(SETTINGS.publisher(json.dumps(profile())), profile())
        for key, value in (("pachd_address", "grpc://other:333"), ("cluster_deployment_id", "other"),
                           ("project", "other"), ("session_token", ""), ("active_transaction", TID)):
            candidate = profile()
            candidate["v2"]["contexts"]["pam"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                SETTINGS.publisher(json.dumps(candidate))
        other = profile()
        other["v2"]["contexts"]["default"] = {}
        with self.assertRaises(ValueError):
            SETTINGS.publisher(json.dumps(other))

    def test_validate_live_deployment_and_robot_before_writes_then_freeze_config(self):
        with TemporaryDirectory() as tmp, patch.object(native, "CONFIG", SETTINGS), \
                patch.object(ChatPPS, "_run") as call:
            path = Path(tmp) / "config"
            path.write_text(json.dumps(profile()))
            valid = [b'{"deployment_id":"cluster-id"}', b'You are "robot:writer"\n',
                     b'robot:writer: [projectWriter]\n']
            for index, changed in [(0, b'{"deployment_id":"wrong"}'), (1, b'You are "pach:root"\n'),
                                   (2, b'robot:writer: [projectOwner]\n')]:
                answers = valid.copy()
                answers[index] = changed
                call.side_effect = answers
                with self.subTest(index=index), self.assertRaises(PipelineError), \
                        native.publisher("/bin/pachctl", path):
                    self.fail("Mismatched publisher accepted")
            call.side_effect = valid
            with native.publisher("/bin/pachctl", path) as (pps, target):
                path.write_text("{}")
                self.assertEqual(json.loads(pps._config.read_text()), profile())
                self.assertEqual(target, SETTINGS.binding("robot:writer"))
                self.assertNotIn(TID, json.dumps(target))
            self.assertFalse(pps._config.exists())
            self.assertTrue(all(c.args[0] in ("inspect", "auth") and "--project" not in c.args
                                for c in call.call_args_list))

    def test_durable_binding_refuses_retargeting_or_unbound_journal(self):
        store = service.Journal.__new__(service.Journal)
        store.db = Mock()
        query = store.db.execute.return_value
        query.fetchone.return_value = None
        target = SETTINGS.binding("robot:writer")
        first = store.load(target)
        self.assertNotIn("_binding", service.public(first))
        query.fetchone.return_value = [deepcopy(first)]
        self.assertEqual(store.load(target), first)
        for key in target:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                store.load({**target, key: "changed"})
        self.assertRaises(RuntimeError, store.load)
        query.fetchone.return_value = [model.seed()]
        self.assertRaises(RuntimeError, store.load, target)

    def test_reviewer_requires_current_grant_origin_and_project(self):
        with TemporaryDirectory() as tmp, patch.object(http, "PRIVATE", Path(tmp)), \
                patch.object(http, "CONFIG", SETTINGS), patch.object(http, "HUMAN", SETTINGS.reviewer), \
                patch.object(http.subprocess, "run") as call:
            (Path(tmp) / "config").write_text(json.dumps(profile()))
            self.assertEqual(http.console_denial("http://localhost:4000", TID)[0], 403)
            call.assert_not_called()
            who = Mock(stdout=f'You are "{SETTINGS.reviewer}"\n'.encode())
            acl = Mock(stdout=f"{SETTINGS.reviewer}: [projectViewer repoReader]\n".encode())
            call.side_effect = [who, acl, who, Mock(stdout=b"")]
            self.assertIsNone(http.console_denial(SETTINGS.origin, TID))
            self.assertEqual(call.call_args.args[0][-3:], ["get", "project", SETTINGS.project])
            self.assertEqual(http.console_denial(SETTINGS.origin, TID)[0], 403)

    def test_receipt_matches_driver_and_dispatched_step_on_completion_and_recovery(self):
        from pach_harness import kube_sandbox as kube
        from test_kube_sandbox import ENV as sandbox_env, Fake

        manager = service.Manager(FakeJournal(), None)
        self.addCleanup(manager.pool.shutdown)
        manager.api(model.CLIENT, "run", dict(conversation="test", request_id="one",
                                            message="[1,2]", steps=[dict(name="first", agent="profile")]))
        run = manager.state["runs"][0]
        node = run["nodes"]["first"]
        node.update(status="executing", attempt_id=TID, commit=TID, _lease="test")
        task = service.packet(run, node)
        with patch.dict(os.environ, sandbox_env), patch.object(kube, "API", return_value=Fake()), \
                patch.object(kube.time, "sleep"), patch.object(service, "CONFIG", SETTINGS):
            self.assertRaises(model.Rejected, service.validate_result, receipt(task), run, node)
            result = kube.invoke(task, Mock())
            wrong = deepcopy(result)
            wrong["sandbox"]["step_sha256"] = kube._digest(kube._request(dict(task, message="[3]"))[0])
            self.assertTrue(kube.valid_receipt(wrong["sandbox"], TID))
            reply = dict(lease="test", attempt_id=TID)
            with self.assertRaisesRegex(model.Rejected, "dispatched step"):
                manager.worker("/complete", dict(reply, result=wrong))
            manager.worker("/complete", dict(reply, result=result))
            saved = manager.state["runs"][0]
            saved.update(status="interrupted")
            saved["nodes"]["first"].update(status="unknown", _result=wrong)
            with self.assertRaisesRegex(model.Rejected, "dispatched step"):
                manager.api(model.HUMAN, "recover", dict(id=saved["id"]))
            saved["nodes"]["first"]["_result"] = result
            recovered = manager.api(model.HUMAN, "recover", dict(id=saved["id"]))
            self.assertEqual(recovered["nodes"]["first"]["status"], "verifying")
        self.assertRaises(model.Rejected, service.validate_result, result, run, node)

    def test_portable_native_pipeline_reuse_and_verification(self):
        cli = ManagedPachctl()
        pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"), project=SETTINGS.project)
        with patch.object(native, "CONFIG", SETTINGS), patch("subprocess.run", side_effect=cli) as calls, \
                patch.dict(PROJECT, name=SETTINGS.project):
            deploy = native.Deployment(pps, "statistics", 1)
            pin = deploy.deploy()
            self.assertEqual(deploy.deploy(), pin)
            spec = deploy.spec
            self.assertNotIn("schedulingSpec", spec)
            self.assertNotIn("desktop-worker", json.dumps(spec))
            self.assertEqual(spec["transform"]["image"], SETTINGS.image)
            self.assertIn(SETTINGS.host, spec["transform"]["cmd"][-2])
            self.assertEqual(spec["pipeline"]["project"], {"name": SETTINGS.project})
            self.assertEqual(spec["input"]["pfs"]["project"], SETTINGS.project)
            commit = deploy.start(PACKET, pin)
            # The pilot fixture initially reports a different project.
            self.assertRaises(PipelineError, deploy.verify, commit, pin, RESULT)
            cli.jobs[f"{deploy.name}@{commit}"]["details"]["input"]["pfs"]["project"] = SETTINGS.project
            deploy.verify(commit, pin, RESULT)
            for call in calls.call_args_list:
                self.assertEqual(call.args[0][-2:], ["--project", SETTINGS.project])
        selector = {"kubernetes.io/arch": "amd64"}
        with patch.object(native, "CONFIG", replace(SETTINGS, selector=selector)):
            spec = native.Deployment(pps, "statistics", 1).spec
            self.assertEqual(spec["schedulingSpec"], {"nodeSelector": selector})
