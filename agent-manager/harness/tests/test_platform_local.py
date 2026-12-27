"""Offline lifecycle checks for local Agent Manager services."""
import json
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from pach_harness import platform_local as local


class LocalServiceTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = root / 'services'
        self.folder.mkdir(mode=0o700)
        self.enterContext(patch.object(local, "ROOT", root))
        self.enterContext(patch.object(local, "SERVICES", self.folder))
        self.enterContext(patch.object(local.os, "umask"))
        self.enterContext(patch.dict(os.environ))
        self.enterContext(patch("builtins.print"))

    def test_exclusive_supervisor_and_detached_launch(self):
        self.assertFalse(local.running())
        with local.acquire():
            self.assertTrue(local.running())
            self.assertIsNone(local.acquire())
            with patch.object(local, "spawn") as spawn:
                local.supervise()
                spawn.assert_not_called()
        self.assertFalse(local.running())
        with patch.object(local.subprocess, "Popen") as process:
            local.spawn(["test"], "worker")
            opts = process.call_args.kwargs
            self.assertTrue(opts["start_new_session"] and opts["close_fds"])
            self.assertEqual(local.subprocess.DEVNULL, opts["stdin"])
            self.assertEqual(self.folder / "worker.log", Path(opts["stdout"].name))
            self.assertIs(opts["stdout"], opts["stderr"])

    def test_wrong_release_or_occupied_port_blocks_start(self):
        data = dict(metadata=dict(annotations={"meta.helm.sh/release-name": "other"},
                                  namespace=local.PILOT), status=dict(readyReplicas=1))
        with patch.object(local.subprocess, "run") as kube, patch.object(local, "spawn") as spawn, \
                patch.object(local, "listening", return_value=True), \
                patch.object(local, "console_ready", return_value=False):
            kube.return_value.stdout = json.dumps(data)
            self.assertEqual(2, local.serve("start"))
            self.assertIn("docker-desktop", kube.call_args.args[0])
            data["metadata"]["annotations"]["meta.helm.sh/release-name"] = local.PILOT
            kube.return_value.stdout = json.dumps(data)
            self.assertEqual(2, local.serve("start"))
            spawn.assert_not_called()

    def test_adopt_no_external_processes_and_restart_exited_child(self):
        first, second = Mock(), Mock()
        first.poll.return_value = 1
        second.poll.return_value = None
        sleeps = 0

        def tick(_):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 11:
                (self.folder / "stop").touch()

        with patch.object(local, "listening", side_effect=lambda port: port == 17671), \
                patch.object(local, "state", return_value=dict(broker={"online": True})), \
                patch.object(local.signal, "signal"), patch.object(local.time, "sleep", tick), \
                patch.object(local, "spawn", side_effect=[first, second]) as spawn:
            local.supervise()
            self.assertEqual(["console", "console"], [call.args[1] for call in spawn.call_args_list])
            second.send_signal.assert_called_once_with(signal.SIGTERM)
            first.send_signal.assert_not_called()
            self.assertFalse(local.running())

    def test_restart_waits_for_a_fresh_heartbeat(self):
        healthy = dict(supervisor=True, console=True, gateway=True, worker=True)
        with patch.object(local, "verify_pilot"), patch.object(local, "running", return_value=False), \
                patch.object(local, "state", return_value=dict(broker={"online": True})), \
                patch.object(local, "spawn") as spawn, patch.object(local.time, "sleep"), \
                patch.object(local.time, "monotonic", side_effect=[0, 1, 18]), \
                patch.object(local, "status", side_effect=[healthy, dict(healthy, worker=False), healthy]) as check:
            self.assertEqual(0, local.serve("start"))
            spawn.assert_called_once()
            self.assertEqual(3, check.call_count)

    def test_no_shutdown_during_work(self):
        with local.acquire(), patch.object(local, "state", return_value=dict(runs=[{"status": "running"}])):
            self.assertEqual(2, local.serve("stop"))
            self.assertFalse((self.folder / "stop").exists())
