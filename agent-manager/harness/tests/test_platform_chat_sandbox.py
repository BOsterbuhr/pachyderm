"""Offline checks for the chat broker, fixed Linux filter, and output boundaries."""
import base64
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
import zlib

from pach_harness import kube_sandbox as kube
from pach_harness import platform_chat_sandbox as broker
from pach_harness import platform_chat_sandbox_guest as guest

if __package__:
    from . import test_kube_sandbox as fixture
else:
    import test_kube_sandbox as fixture


RESULT = dict(stdout="42", stderr="", exit_code=0, files={"answer.txt": "42"})
ENV = dict(fixture.ENV, PAM_CHAT_SANDBOX="kubernetes")


class ChatBroker(unittest.TestCase):
    def setUp(self):
        self.cancel = Event()
        self.api = fixture.Fake()
        self.api.reply = guest._encode(RESULT).decode()
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.enterContext(patch.object(kube, "API", return_value=self.api))
        self.enterContext(patch.object(kube.time, "sleep", return_value=None))

    def call(self, **values):
        return broker.run(**dict(dict(language="python", code="print(6 * 7)", files={}, cancel=self.cancel), **values))

    def test_manager_configuration_requires_opt_in_and_projected_identity(self):
        with TemporaryDirectory() as temp, patch.object(kube, "_SA", Path(temp)):
            self.assertFalse(broker.available())
            for name in ("namespace", "token", "ca.crt"):
                (Path(temp) / name).write_text("manager")
            self.assertTrue(broker.available())
            (Path(temp) / "namespace").write_text(ENV["PAM_SANDBOX_NAMESPACE"])
            self.assertFalse(broker.available())
        del os.environ["PAM_CHAT_SANDBOX"]
        with self.assertRaises(broker.SandboxError):
            self.call()
        self.assertFalse(self.api.calls)

    def test_each_attempt_is_disposable_offline_and_input_bound(self):
        previous = None
        for language in ("python", "shell"):
            result = self.call(language=language, code="echo TEST-PAYLOAD", files={"x.txt": "雪"}, timeout=300)
            name = result.pop("sandbox")
            self.assertEqual(result, RESULT)
            self.assertNotEqual(previous, name)
            previous = name
            self.assertEqual(self.api.job["metadata"]["name"], name)
            self.assertNotIn("TEST-PAYLOAD", json.dumps(self.api.job))
            packet = json.loads(self.api.config["data"]["request"])
            self.assertEqual(packet["request"], dict(language=language, code="echo TEST-PAYLOAD",
                                                     files={"x.txt": "雪"}, timeout=300))
            spec = self.api.job["spec"]
            self.assertEqual(spec["backoffLimit"], 0)
            self.assertEqual(spec["activeDeadlineSeconds"], 390)
            pod = spec["template"]["spec"]
            self.assertEqual(pod["activeDeadlineSeconds"], 390)
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertFalse(pod["enableServiceLinks"])
            self.assertEqual(pod["runtimeClassName"], "kata")
            self.assertEqual(pod["volumes"][1]["emptyDir"], {"medium": "Memory", "sizeLimit": "16Mi"})
            container, = pod["containers"]
            self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
            self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
            self.assertEqual(container["command"][-1], broker._GUEST.read_text())
            self.assertTrue(self.api.config["immutable"])
            self.assertFalse(self.api.objects)
        self.assertEqual(self.api.deny_all.call_count, 4)

    def test_supervisor_failure_preserves_workspace_and_pinned_placement(self):
        os.environ["PAM_CHAT_SANDBOX_NODE"] = "isolated-worker"
        for code in (124, 125):
            self.api.reply = guest._encode(guest._error("limit", code)).decode()
            answer = self.call(files={"source.py": "print(42)"})
            self.assertEqual(answer["files"], {"source.py": "print(42)"})
            self.assertEqual(answer["exit_code"], code)
            self.assertEqual(self.api.job["spec"]["template"]["spec"]["nodeSelector"],
                             {"kubernetes.io/hostname": "isolated-worker"})
        self.api.alter = lambda pod: pod["spec"].pop("nodeSelector")
        self.api.calls.clear()
        with self.assertRaisesRegex(broker.SandboxError, "placement"):
            self.call()
        self.assertNotIn(("POST", "configmaps"), self.api.calls)

    def test_mutated_pod_cannot_get_configmap(self):
        self.api.alter = lambda pod: pod["spec"]["volumes"].append({"name": "forbidden", "secret": {}})
        with self.assertRaises(broker.SandboxError):
            self.call()
        self.assertNotIn(("POST", "configmaps"), self.api.calls)
        self.assertFalse(self.api.objects)

    def test_lost_response_never_replays(self):
        self.api.lose = "configmaps"
        with self.assertRaises(broker.SandboxError) as error:
            self.call()
        self.assertNotIn("private", str(error.exception))
        self.assertFalse(self.api.objects)
        self.assertEqual(self.api.calls.count(("POST", "configmaps")), 1)

    def test_cancel_before_and_during_job(self):
        self.cancel.set()
        with self.assertRaisesRegex(broker.SandboxError, "cancelled"):
            self.call()
        self.assertFalse(self.api.calls)
        self.cancel.clear()
        with patch.object(kube.time, "sleep", side_effect=lambda delay: self.cancel.set()):
            with self.assertRaisesRegex(broker.SandboxError, "cancelled"):
                self.call()
        self.assertIn(("DELETE", "configmaps"), self.api.calls)
        self.assertFalse(self.api.objects)

    def test_invalid_inputs_never_reach_api(self):
        for update in [dict(language="bash"), dict(timeout=0), dict(timeout=True), dict(timeout=301),
                       dict(code="x" * 16385), dict(code="x\0y"), dict(code="\ud800"),
                       dict(files={"a": "雪" * 3000, "b": "雪" * 3000}),
                       dict(files={str(i): "" for i in range(9)}),
                       *[dict(files={key: "x"}) for key in ("a/b", "..", "/a", ".source", "nul\0", "bad\n")]]:
            with self.assertRaises(broker.SandboxError):
                self.call(**update)
        self.assertFalse(self.api.calls)

    def test_treat_guest_response_as_hostile(self):
        for reply in ["!", self.api.reply[:-4], base64.b64encode(zlib.compress(b" " * 100000)).decode(),
                      *[guest._encode({**RESULT, **updates}).decode() for updates in
                        [dict(stdout="a" * 2049), dict(exit_code=True), dict(exit_code=256), dict(unknown="x"),
                         dict(files={"../a": "x"}), dict(files={"a": "x" * 17000})]]]:
            self.api.reply = reply
            with self.assertRaises(broker.SandboxError):
                self.call()
            self.assertFalse(self.api.objects)


class GuestGuard(unittest.TestCase):
    def test_shell_stops_on_empty_input_and_unset_variables(self):
        with TemporaryDirectory() as folder:
            def run(source):
                Path(folder, ".source").write_text(source)
                return subprocess.run(guest._command("shell"), cwd=folder, env={"PATH": "/usr/bin:/bin"},
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True)

            for source in ("read x; echo $((x + 5))", "echo $unset_value", "false; echo success"):
                result = run(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
            Path(folder, "input.txt").write_text("12")
            valid = run("x=$(cat input.txt); echo $((x + 5))")
            self.assertEqual((valid.returncode, valid.stdout), (0, "17\n"))

    def test_forbidden_paths_and_oversize_outputs(self):
        with TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            (work / ".source").write_text("source")
            (work / "a.py").write_text("print(42)")
            self.assertEqual(guest._files(work), {"a.py": "print(42)"})
            bad = work / "bad"
            for make in (lambda: bad.write_bytes(b"\xff"), lambda: bad.write_bytes(b"a" * 16384),
                         lambda: bad.symlink_to(work / "a.py"), lambda: os.link(work / "a.py", bad),
                         lambda: os.mkfifo(bad)):
                make()
                with self.assertRaises(ValueError):
                    guest._files(work)
                bad.unlink()
            link = Path(temp) / "link"
            link.symlink_to(work)
            with self.assertRaises(OSError):
                guest._files(link)

    def test_fail_closed_on_unsupported_abi_and_deny_sockets_for_each_supported_abi(self):
        def verdict(program, arch, syscall):
            idx = 0
            while idx < program.length:
                op = program.filter[idx]
                if op.code == 0x20:
                    acc = {4: arch, 0: syscall}[op.k]
                elif op.code in (0x15, 0x35):
                    matches = acc == op.k if op.code == 0x15 else acc >= op.k
                    idx += op.jt if matches else op.jf
                else:
                    self.assertEqual(op.code, 0x06)
                    return op.k
                idx += 1
            self.fail("Missing BPF verdict")
        with self.assertRaises(RuntimeError):
            guest._filter("unsupported")
        for machine, arch, calls in [("aarch64", 0xC00000B7, [198, 199, 203, 157, 154]),
                                     ("x86_64", 0xC000003E, [41, 42, 53, 109, 112])]:
            p = guest._filter(machine)
            self.assertEqual(verdict(p, arch, 0), 0x7fff0000)
            self.assertEqual(verdict(p, 1, 0), 0x80000000)
            for nr in [*calls, 425, 426, 427, 438, 512, 0x40000000]:
                self.assertNotEqual(verdict(p, arch, nr), 0x7fff0000)

    def test_compressed_transport_never_silently_truncates(self):
        body = guest._encode(dict(RESULT, files={"big": "x" * 16384}))
        self.assertEqual(len(broker._result(body.decode())["files"]["big"]), 16384)
        body = guest._encode(dict(RESULT, files={"noise": os.urandom(6000).hex()}))
        self.assertLess(len(body), 4096)
        self.assertEqual(broker._result(body.decode())["exit_code"], 125)
