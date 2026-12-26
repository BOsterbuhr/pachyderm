"""Drive two independent mTLS listeners against the same companion admission."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
from threading import Barrier
import unittest

from pach_harness.dispatch_demo import certificates

if __package__:
    from . import test_companion_restart as companion, test_tool_service as tools
else:
    import test_companion_restart as companion
    import test_tool_service as tools


PIN = "b" * 64
FINISH = tools.call("complete", result="HOLD")


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for disposable credentials")
class ControlledServiceTests(unittest.TestCase):
    # Reuse the wire tests' process lifetime and client helpers, with a new command.
    server = tools.ToolServiceTests.server
    host = tools.ToolServiceTests.host
    failure = tools.ToolServiceTests.failure

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tls = Path(tmp.name)
        clients = {k: (v["tenant"], v["project"], v["role"]) for k, v in tools.PEERS.items()}
        cls.pins = certificates(cls.tls, "review", principals=clients)

    def setUp(self):
        # The companion and step listeners trust different temporary CAs.
        self.control = companion.CompanionRestart()
        self.addCleanup(self.control.doCleanups)
        self.control.setUp()
        self.cli = self.control.client
        self.root = self.control.tmp
        self.policy = self.root / "steps.json"
        self.allow(*tools.PEERS)
        self.admission = dict(schema=1, tenant="pilot", project="review", key="example",
                              goal="Check capacity", budget=3,
                              actors=dict(a1=self.pins["manager"], a2=self.pins["child"]))
        self.config = self.root / "admission.json"
        self.config.write_text(json.dumps(self.admission))
        self.config.chmod(0o600)
        self.report = self.root / "summary.json"

    def allow(self, *names):
        peers = [dict(sha256=self.pins[name], **tools.PEERS[name]) for name in names]
        self.policy.write_text(json.dumps(dict(schema=1, principals=peers)))

    def submit(self):
        self.row = self.cli("manager", "submit", "--revision", PIN, "--budget", "3",
                            "--key", "example", "--goal", "Check capacity")
        self.submitted = self.row["run_id"]

    def command(self, create, *, run=None, revision=PIN, database=None):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.endpoint = f"https://127.0.0.1:{sock.getsockname()[1]}"
        return companion.PYTHON + [
            "pach_harness.tool_service", "--endpoint", self.endpoint,
            "--control-db", database or self.control.db, "--run-id", run or self.submitted,
            "--revision", revision, "--admission", self.config,
            "--identity-policy", self.policy, "--tls-dir", self.tls / "service",
        ] + (["--create"] if create else [])

    def test_retry_across_restarts_spends_once_and_completes_companion(self):
        with self.control.server():
            self.submit()
            with self.server(create=True):
                self.assertEqual(self.run_id, self.submitted)
                first = self.host().step(call_id="spawn", checkpoint=0, call=tools.SPAWN)
                self.assertEqual(first["data"]["outcome"]["result"], {"id": "a2"})
                self.assertEqual(self.cli("observer", "inspect", self.submitted), self.row | {"remaining": 2})

        with self.control.server(), self.server():
            self.assertEqual(self.run_id, self.submitted)
            parent, child = self.host(), self.host("child")
            retry = parent.step(call_id="spawn", checkpoint=0, call=tools.SPAWN)
            self.assertNotEqual(first["delivery_id"], retry["delivery_id"])
            self.assertEqual(first["data"], retry["data"])
            self.failure("permission_denied", child)  # Cannot read a different actor's receipt.
            self.failure("conflict", parent, proposal=tools.call("spawn_agent", name="Other", task="Check"))
            self.failure("permission_denied", parent, "premature", 1, FINISH)
            self.assertEqual(self.cli("observer", "inspect", self.submitted), self.row | {"remaining": 2})
            child.step(call_id="child", checkpoint=1, call=FINISH)
            self.assertEqual(self.cli("observer", "inspect", self.submitted), self.row | {"remaining": 1})
            done = parent.step(call_id="finish", checkpoint=2, call=FINISH)
            self.assertEqual(done["data"]["outcome"]["result"], {"status": "completed"})
            replay = parent.step(call_id="finish", checkpoint=2, call=FINISH)
            self.assertEqual(replay["data"], done["data"])
            self.assertNotEqual(replay["delivery_id"], done["delivery_id"])
            exported = self.cli("observer", "export", self.submitted, "--output", self.report)
            self.assertEqual(exported, self.row | dict(remaining=0, state="completed", status="ready",
                                                       integrity="unsigned", target_effect="unknown"))
            self.assertEqual(json.loads(self.report.read_bytes()), exported)

    def test_concurrent_listeners_share_one_turn(self):
        ready = Barrier(2)

        def spawn(host):
            ready.wait(timeout=5)
            return host.step(call_id="spawn", checkpoint=0, call=tools.SPAWN)

        with self.control.server():
            self.submit()
            with self.server(create=True):
                first = self.host()
                with self.server(), ThreadPoolExecutor(max_workers=2) as pool:
                    left, right = pool.map(spawn, [first, self.host()])
                    self.assertEqual(left["data"], right["data"])
                    self.assertNotEqual(left["delivery_id"], right["delivery_id"])
                    self.assertEqual(self.cli("observer", "inspect", self.submitted),
                                     self.row | {"remaining": 2})
                    self.cli("manager", "suspend", self.submitted)
                    self.failure("permission_denied", first)
                    self.failure("permission_denied", self.host())

    def test_authority_and_suspension_cover_child_and_cached_parent(self):
        with self.control.server():
            self.submit()
            with self.server(create=True):
                parent, child = self.host(), self.host("child")
                for name in ("foreign", "observer", "peer", "child"):
                    self.failure("permission_denied", self.host(name))
                put = tools.call("pfs_put", path="report.md", content="HOLD")
                self.failure("permission_denied", parent, "file", 0, put)
                # A valid turn that encounters a missing artifact spends one unit
                # and leaves the checkpoint unchanged, including on redelivery.
                for _ in range(2):
                    self.failure("tool_rejected", parent, "read", 0, tools.call("pfs_get", commit="c1"))
                self.assertEqual(self.cli("observer", "inspect", self.submitted)["remaining"], 2)
                parent.step(call_id="spawn", checkpoint=0, call=tools.SPAWN)
                self.failure("permission_denied", child, "upload", 1, put)
                self.allow("child")
                self.failure("permission_denied", parent)
                self.allow("child", "manager")
                parent.step(call_id="spawn", checkpoint=0, call=tools.SPAWN)
                self.assertEqual(self.cli("manager", "suspend", self.submitted),
                                 self.row | dict(remaining=1, state="suspended"))
                self.failure("permission_denied", child, "child", 1, FINISH)
                self.failure("permission_denied", parent)
                summary = self.cli("observer", "export", self.submitted, "--output", self.report)
                self.assertEqual((summary["status"], summary["remaining"]), ("pending", 1))
                self.assertFalse(self.report.exists())

    def test_startup_requires_original_submission_and_immutable_actor_mapping(self):
        def refuse(create, **kwargs):
            process = subprocess.run(self.command(create, **kwargs), cwd=tools.ROOT,
                                     capture_output=True, timeout=8)
            self.assertEqual((process.returncode, process.stdout), (1, b""))
            self.assertNotIn(str(self.control.db).encode(), process.stderr)

        with self.control.server():
            self.submit()
            missing = self.root / "missing.db"
            refuse(True, database=missing)
            self.assertFalse(missing.exists())
            refuse(False)
            refuse(True, run="0" * 32)
            refuse(True, revision="c" * 64)
            for change in (dict(goal="Changed"), dict(key="other"), dict(tenant="other"),
                           dict(project="other"), dict(budget=4)):
                with self.subTest(change=change):
                    self.config.write_text(json.dumps(self.admission | change))
                    refuse(True)
            self.config.write_text(json.dumps(self.admission))
            with self.server(create=True):
                self.assertEqual(self.run_id, self.submitted)
            refuse(True)
            self.admission["actors"]["a2"] = self.pins["peer"]
            self.config.write_text(json.dumps(self.admission))
            refuse(False)
            self.assertEqual(self.cli("observer", "inspect", self.submitted), self.row)
