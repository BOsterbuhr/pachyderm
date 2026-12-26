"""No gateway, Docker, credentials or external binaries required."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from pach_harness import live_shell as shell


class Gateway:
    """Model only the released commands used by the broker, including async delete."""

    def __init__(self):
        self.profile = dict(name="pam-pilot", endpoint="https://127.0.0.1:17670",
                            type="local", auth="mtls", source="user", is_remote=False)
        driver = dict(name="docker", capabilities=dict(driver_name="docker", driver_version="0.1.10"))
        self.info = dict(gateway="pam-pilot", server=self.profile["endpoint"], auth=None,
                         version="0.1.10", status="healthy", compute_drivers=[driver])
        self.version = b"openshell 0.1.10\n"
        self.calls = []
        self.item = None
        self.overrides = {}
        self.attached = []
        self.exec_result = b'{"ok":true,"uid":1500,"gid":1500}'
        self.delay = self.lose_create = self.offline = self.deleting = False
        self.next_page = ""

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        command = " ".join(args[:2])
        if command == "--version":
            return self.version
        if command == "gateway list":
            return shell._encode([self.profile])
        if command == "gateway info":
            return shell._encode(self.info)
        if command == "policy lint":
            self.policy = json.loads(Path(args[2]).read_bytes())
            return b""
        if command == "sandbox create":
            key, nonce = args[args.index("--label") + 1].split("=")
            self.item = dict(name=args[args.index("--name") + 1], id="opaque-1",
                             labels={key: nonce}, workspace="default", phase="Ready")
            if self.lose_create:
                raise shell.LiveShellError("lost create response")
            return shell._encode(self.item)
        if command == "sandbox get":
            details = dict(self.item, policy=self.policy, current_policy_version=1, revision=1,
                           policy_source="sandbox", restart_policy="never")
            return shell._encode({**details, **self.overrides})
        if command == "sandbox provider":
            return shell._encode(dict(providers=self.attached, next_page_token=""))
        if command == "sandbox exec":
            self.request = json.loads(kwargs["data"])
            if isinstance(self.exec_result, BaseException):
                raise self.exec_result
            return self.exec_result
        if command == "sandbox list":
            if self.offline:
                raise shell.LiveShellError("inventory unavailable")
            page = [self.item] if self.item else []
            if self.deleting and not self.delay:
                self.item = None
            return shell._encode(dict(sandboxes=page, next_page_token=self.next_page))
        if command == "sandbox delete":
            if args != ("sandbox", "delete", self.item["name"]):
                raise AssertionError("not an exact delete")
            self.deleting = True
            return b""
        raise AssertionError(command)

    def operations(self):
        return [" ".join(a[:2]) for a in self.calls]


class LiveShellTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.options = dict(cli=sys.executable, home=self.home, gateway="pam-pilot",
                            image="docker.io/library/python@sha256:" + "a" * 64)
        self.shell = shell.LiveOpenShell(**self.options)
        self.fake = Gateway()
        self.shell._call = self.fake
        self.enterContext(mock.patch.object(shell.time, "sleep"))

    def test_fresh_sandbox_policy_and_verified_deletion(self):
        result = self.shell.run()
        self.assertTrue(result["deleted"])
        self.assertRegex(result["sandbox"], r"^pam-[0-9a-f]{15}$")
        self.assertEqual(result["result"], dict(ok=True, uid=1500, gid=1500))
        self.assertFalse(list(self.home.iterdir()))
        calls = self.fake.operations()
        self.assertEqual(calls[calls.index("sandbox create"):],
                         ["sandbox create", "sandbox get", "sandbox provider", "sandbox exec",
                          "sandbox get", "sandbox provider", "sandbox list", "sandbox delete",
                          "sandbox list", "sandbox list"])
        self.assertFalse(self.fake.policy.get("network_policies"))
        self.assertEqual(self.fake.policy["landlock"]["compatibility"], "hard_requirement")
        self.assertEqual(self.fake.policy["filesystem_policy"]["read_write"], ["/tmp", "/dev/null"])
        create = self.fake.calls[calls.index("sandbox create")]
        self.assertIn("--no-auto-providers", create)
        self.assertIn(self.options["image"], create)
        self.assertFalse(set(create) & {"--provider", "--parent", "--env", "--env-from",
                                        "--upload", "--driver-config-json", "--forward"})
        self.fake.deleting = False
        self.assertNotEqual(self.shell.run()["sandbox"], result["sandbox"])

    def test_trusted_step_uses_only_stdin(self):
        source = "import sys, json\nprint(json.dumps(json.load(sys.stdin)))"
        payload = dict(text="synthetic note $(ignored)")
        self.fake.exec_result = shell._encode(payload)
        result = self.shell.run(source=source, payload=payload)
        self.assertEqual(result["result"], payload)
        self.assertEqual(self.fake.request, dict(payload=payload, source=source))
        argv = next(a for a in self.fake.calls if a[:2] == ("sandbox", "exec"))
        self.assertIn("--no-login-shell", argv)
        self.assertIn("--no-tty", argv)
        self.assertNotIn(source, argv)
        self.assertNotIn(payload["text"], " ".join(argv))
        compile(argv[-1], "<bootstrap>", "exec")

    def test_guest_bootstrap_with_simulated_identity_and_socket_event(self):
        # A separate interpreter confines the guest's resource limits and audit
        # hook. No network operation, user change or sandbox is actually made.
        fake_identity = ("import os\nos.getuid = os.getgid = lambda: 1500\n"
                         "os.path.lexists = lambda path: False\n")
        source = """
import json, os, sys
try:
    sys.audit('socket.connect', None, None)
except PermissionError:
    print(json.dumps([json.load(sys.stdin), dict(os.environ), "denied"]))
"""
        request = shell._encode(dict(source=source, payload={"sample": "offline"}))
        argv = [sys.executable, "-I", "-B", "-S", "-c", fake_identity + shell._BOOTSTRAP]
        completed = subprocess.run(argv, input=request, capture_output=True, timeout=5,
                                   env={"UNRELATED": "discard"}, check=True)
        self.assertEqual(json.loads(completed.stdout), [{"sample": "offline"}, {}, "denied"])
        rejected = subprocess.run(argv, input=request, capture_output=True, timeout=5,
                                  env={"PACH_TOKEN": "synthetic"})
        self.assertEqual(rejected.returncode, 72)
        self.assertFalse(rejected.stdout)

    def test_refuses_ambient_or_mutable_configuration(self):
        for extra in (dict(cli="openshell"), dict(home="."), dict(home=Path.home()),
                      dict(gateway="../pilot"), dict(image="python:latest"),
                      dict(image="/tmp/archive@sha256:" + "a" * 64)):
            with self.subTest(extra=extra), self.assertRaises(shell.LiveShellError):
                shell.LiveOpenShell(**{**self.options, **extra})

    def test_no_contact_before_local_mtls_registration(self):
        for key, value in [("type", "remote"), ("source", "system"), ("auth", "plaintext"),
                           ("endpoint", "https://example.org:17670"), ("is_remote", True)]:
            with self.subTest(key=key), mock.patch.dict(self.fake.profile, {key: value}):
                with self.assertRaises(shell.LiveShellError):
                    self.shell.run()
        self.assertNotIn("gateway info", self.fake.operations())

    def test_version_and_driver_gate(self):
        self.fake.version = b"openshell 0.1.14"
        with self.assertRaises(shell.LiveShellError):
            self.shell.run()
        self.fake.version = b"openshell 0.1.10"
        for key, value in [("status", "starting"), ("version", "0.1.9"),
                           ("compute_drivers", []), ("server", "https://localhost:8123")]:
            with self.subTest(key=key), mock.patch.dict(self.fake.info, {key: value}):
                with self.assertRaises(shell.LiveShellError):
                    self.shell.run()
        self.assertNotIn("sandbox create", self.fake.operations())

    def test_vm_requires_explicit_matching_driver(self):
        with self.assertRaisesRegex(shell.LiveShellError, "unsupported"):
            shell.LiveOpenShell(**self.options, driver="auto")
        vm = shell.LiveOpenShell(**self.options, driver="vm")
        vm._call = self.fake
        with self.assertRaisesRegex(shell.LiveShellError, "expected dedicated"):
            vm.run()
        capabilities = dict(driver_name="openshell-driver-vm", driver_version="0.1.10")
        self.fake.info["compute_drivers"] = [dict(name="vm", capabilities=capabilities)]
        with self.assertRaisesRegex(shell.LiveShellError, "expected dedicated"):
            self.shell.run()
        for key, value in [("driver_version", "0.1.14"), ("driver_name", "docker")]:
            with mock.patch.dict(capabilities, {key: value}), self.assertRaises(shell.LiveShellError):
                vm.run()
        self.assertNotIn("sandbox create", self.fake.operations())
        result = vm.run()
        self.assertEqual(result["driver"], "vm")
        self.assertTrue(result["deleted"])
        self.assertEqual(self.fake.policy["process"], {"run_as_user": "1500", "run_as_group": "1500"})

    def test_invalid_inputs_never_spawn(self):
        for value in (float("nan"), "x" * 65537, Path("../data")):
            with self.assertRaises(shell.LiveShellError):
                self.shell.run(payload=value)
        self.assertEqual(self.fake.calls, [])

    def test_policy_mismatch_prevents_exec_and_cleans_up(self):
        for key, value in [("phase", "Starting"), ("current_policy_version", 0),
                           ("configuration_admission", {"state": "rejected"}),
                           ("policy_source", "global"), ("revision", None),
                           ("policy", {**shell._POLICY, "network_policies": {"allow": {}}}),
                           ("policy", {**shell._POLICY, "landlock": {"compatibility": "best_effort"}})]:
            with self.subTest(key=key):
                fake = Gateway()
                fake.overrides[key] = value
                self.shell._call = fake
                with self.assertRaises(shell.LiveShellError):
                    self.shell.run()
                self.assertNotIn("sandbox exec", fake.operations())
                self.assertIsNone(fake.item)

    def test_reject_provider(self):
        self.fake.attached.append("unexpected-provider")
        with self.assertRaises(shell.LiveShellError):
            self.shell.run()
        self.assertNotIn("sandbox exec", self.fake.operations())
        self.assertIsNone(self.fake.item)

    def test_revision_change_discards_step_result(self):
        with mock.patch.object(self.shell, "_verify", side_effect=[1, 2]):
            with self.assertRaisesRegex(shell.LiveShellError, "revision changed"):
                self.shell.run()
        self.assertIn("sandbox exec", self.fake.operations())
        self.assertIsNone(self.fake.item)

    def test_failed_or_cancelled_step_disposes(self):
        for outcome in [KeyboardInterrupt(), shell.LiveShellError("timeout"),
                        b'{"a":1,"a":2}', b'NaN', b"invalid", b'{"ok":true}']:
            fake = Gateway()
            self.shell._call = fake
            fake.exec_result = outcome
            with self.assertRaises((shell.LiveShellError, KeyboardInterrupt)):
                self.shell.run()
            self.assertIsNone(fake.item)
            self.assertFalse(list(self.home.iterdir()))

    def test_lost_response_recover_after_outage(self):
        self.fake.lose_create = self.fake.offline = True
        with self.assertRaisesRegex(shell.LiveShellError, "recovery required"):
            self.shell.run()
        marker, = self.home.glob("*.pending")
        self.assertNotIn("sandbox exec", self.fake.operations())
        self.fake.offline = False
        restarted = shell.LiveOpenShell(**self.options)
        restarted._call = self.fake
        nonce = self.fake.item["labels"]["pam-attempt"]
        self.fake.item["labels"]["pam-attempt"] = "foreign"
        with self.assertRaisesRegex(shell.LiveShellError, "quarantined"):
            restarted.reap(marker.stem)
        self.assertNotIn("sandbox delete", self.fake.operations())
        self.fake.item["labels"]["pam-attempt"] = nonce
        restarted.reap(marker.stem)
        self.assertIsNone(self.fake.item)
        self.assertFalse(marker.exists())

    def test_unconfirmed_deletion_never_returns_success(self):
        self.fake.delay = True
        with self.assertRaisesRegex(shell.LiveShellError, "deletion unconfirmed"):
            self.shell.run()
        marker, = self.home.glob("*.pending")
        self.fake.item["id"] = "other-id"
        with self.assertRaisesRegex(shell.LiveShellError, "quarantined"):
            self.shell.reap(marker.stem)
        self.assertEqual(self.fake.operations().count("sandbox delete"), 1)

    def test_partial_inventory_is_never_absence(self):
        self.fake.next_page = "second"
        with self.assertRaisesRegex(shell.LiveShellError, "incomplete"):
            self.shell.run()
        self.assertNotIn("sandbox delete", self.fake.operations())

    def test_subprocess_is_scoped_bounded_and_redacted(self):
        cli = self.home / "fake-cli"
        cli.write_text(f"#!{sys.executable}\n" + """
import json, os, sys, time
if sys.argv[-1] == 'stall':
    time.sleep(2)
if sys.argv[-1] == 'fail':
    print('sensitive', file=sys.stderr)
    raise SystemExit(4)
print(json.dumps([sys.argv[1:], os.environ.get('PACH_TOKEN'), os.getenv('HOME')]))
""")
        cli.chmod(0o700)
        broker = shell.LiveOpenShell(**{**self.options, "cli": cli})
        with mock.patch.dict(os.environ, {"PACH_TOKEN": "sensitive"}):
            args, token, home = json.loads(broker._call("gateway", "info"))
        self.assertEqual(args, ["--gateway", "pam-pilot", "--workspace", "default", "gateway", "info"])
        self.assertIsNone(token)
        self.assertEqual(home, str(self.home))
        with self.assertRaisesRegex(shell.LiveShellError, "output limit"):
            broker._call("large", limit=10)
        with self.assertRaisesRegex(shell.LiveShellError, "timed out"):
            broker._call("stall", timeout=0.02)
        with self.assertRaisesRegex(shell.LiveShellError, "exited 4") as error:
            broker._call("fail")
        self.assertNotIn("sensitive", str(error.exception))
