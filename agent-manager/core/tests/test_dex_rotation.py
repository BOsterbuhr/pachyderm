"""Offline rehearsal tests. Replace all issuer traffic and Docker invocations."""
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import dex_rotation as runner
import dex_rotation_probe as verifier


class InvalidSignature(Exception):
    pass


class Expired(Exception):
    pass


class Simulation:
    pach_auth = SimpleNamespace(Blocked=runner.provider.Blocked)
    exceptions = SimpleNamespace(InvalidSignatureError=InvalidSignature, ExpiredSignatureError=Expired)

    def __init__(self, fault=None):
        self.seconds = 0
        self.fault = fault

    def monotonic(self):
        return self.seconds

    time = monotonic

    def sleep(self, seconds):
        self.seconds += seconds

    def _request(self, context, path):
        if path == "/dex/.well-known/openid-configuration":
            return {}
        if path != "/dex/keys":
            raise AssertionError
        keys = []
        if self.seconds < 42 or self.fault == "retained":
            keys.append(dict(kid="old"))
        if self.seconds >= 12 and self.fault != "no_change":
            keys.append(dict(kid="new"))
        return dict(keys=keys)

    def _discovery(self, doc):
        pass

    def _authorize(self, context, profile, secret):
        key = "old" if self.seconds < 12 else "new"
        return key, key, str(self.seconds)

    def get_unverified_header(self, token):
        return dict(kid=token)

    def _verify_login(self, token, key, nonce, email, policy):
        if token != key and self.fault != "wrong_key":
            raise InvalidSignature
        if token == "old" and self.seconds >= 30 and self.fault != "unexpired":
            raise Expired
        who = "other" if token == "new" and self.fault == "identity" else "subject"
        return None, who, self.seconds + 30

    def _public_key(self, token, keys):
        if self.fault == "retired":
            return token
        raise self.pach_auth.Blocked("missing_signing_key")


class RotationTests(unittest.TestCase):
    def test_only_loopback_may_be_up(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "bonding_masters").touch()
        for name, flags in (("lo", "0x9"), ("gre0", "0x80"), ("erspan0", "0x0")):
            (root / name).mkdir()
            (root / name / "flags").write_text(flags)
        verifier._isolated(root)
        (root / "gre0/flags").write_text("0x81")
        with self.assertRaises(ValueError):
            verifier._isolated(root)
        (root / "gre0/flags").write_text("0x80")
        (root / "lo/flags").write_text("0x8")
        with self.assertRaises(ValueError):
            verifier._isolated(root)

    def test_only_four_pinned_wheels(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("pyjwt-2.15.1", "cryptography-51.0.1", "cffi-2.1.1", "pycparser-3.12"):
            (root / (name + "-synthetic.whl")).write_bytes(b"example")
        self.assertEqual(len(runner._wheels(root)), 4)
        (root / "pyjwt-2.15.1-second.whl").write_bytes(b"extra")
        with self.assertRaises(ValueError):
            runner._wheels(root)
        (root / "pyjwt-2.15.1-second.whl").unlink()
        (root / "pyjwt-2.15.1-synthetic.whl").unlink()
        with self.assertRaises(ValueError):
            runner._wheels(root)

    def test_rotation_requires_positive_and_negative_controls_within_deadline(self):
        flow = Simulation()
        verifier.exercise(flow, flow, None, dict(email="user"), "client", None, clock=flow)
        self.assertEqual(flow.seconds, 42)
        for fault in ("no_change", "retained", "retired", "unexpired", "wrong_key", "identity"):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                flow = Simulation(fault)
                verifier.exercise(flow, flow, None, dict(email="user"), "client", None, clock=flow)
            self.assertLessEqual(flow.seconds, 110)

    def test_only_synthetic_inputs_are_shared(self):
        def prepare(folder):
            folder.mkdir(mode=0o700)
            for name, content in (("clients.json", dict(secret="opaque", users=[])),
                                  ("reviewer.json", dict(email="synthetic", password="private"))):
                path = folder / name
                path.write_bytes(json.dumps(content).encode())
                path.chmod(0o600)
            (folder / "tls.key").write_bytes(b"server-key")
            (folder / "ca.crt").write_bytes(b"public-certificate")

        with tempfile.TemporaryDirectory() as tmp, patch.object(runner.provider, "_prepare", prepare):
            issuer, client = runner._profiles(Path(tmp) / "fresh")
        self.assertEqual(set(issuer), {"config.yaml", "tls.crt", "tls.key"})
        self.assertEqual(set(client), {"ca.crt", "login.json"})
        config = json.loads(issuer["config.yaml"])
        self.assertEqual(config["web"]["https"], "127.0.0.1:15556")
        self.assertEqual(config["expiry"], dict(signingKeys="12s", idTokens="30s"))
        self.assertNotIn(b"private", issuer["config.yaml"])
        self.assertNotIn(b"server-key", runner._archive(client))
        with tarfile.open(fileobj=BytesIO(runner._archive(issuer))) as tar:
            self.assertTrue(all(m.isfile() and m.mode == 0o600 for m in tar))
        with self.assertRaises(ValueError):
            runner._archive({"../external": b""})

    def test_only_exact_container_network_is_accepted(self):
        for net in ("bridge", "host", "container:alias", "container:" + "f" * 12):
            with self.assertRaises(ValueError):
                runner._create(runner.PYTHON, net, runner._CHECK)
        with self.assertRaises(ValueError):
            runner._create(runner.DEX, "host", runner._ISSUE)

    def test_mock_runner_checks_network_and_always_removes_its_own_containers(self):
        dex, python = "a" * 64, "b" * 64
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        socket = root / ".docker/run/docker.sock"
        socket.parent.mkdir(parents=True)
        socket.touch()
        for fail in (False, True):
            commands = []

            def invoke(args, **options):
                self.assertEqual(options["env"]["DOCKER_HOST"], "unix://" + str(socket))
                self.assertFalse("DOCKER_CONTEXT" in options["env"])
                self.assertNotIn("secret-input", " ".join(args))
                commands.append(args[1:])
                if args[1] == "info":
                    output = b"Docker Desktop"
                elif args[1] == "create":
                    self.assertIn("--pull=never", args)
                    self.assertIn("--read-only", args)
                    self.assertIn("--cap-drop=ALL", args)
                    if runner.DEX in args:
                        self.assertEqual(args[args.index("--network") + 1], "none")
                        output = dex.encode()
                    else:
                        self.assertEqual(args[args.index("--network") + 1], "container:" + dex)
                        output = python.encode()
                elif args[1] == "inspect":
                    output = b"true"
                elif args[1] == "start":
                    self.assertEqual(args[-1], python)
                    self.assertIn(b"secret-input", options["input"])
                    if fail:
                        raise subprocess.TimeoutExpired("secret-input", timeout=5)
                    output = b"rotation_verified"
                elif args[1] == "rm":
                    output = args[-1].encode()
                else:
                    raise AssertionError(args[1])
                return SimpleNamespace(stdout=output)

            process = Mock()
            process.poll.return_value = None
            with (patch.object(runner, "_wheels", return_value={}),
                  patch.object(runner, "_sources", return_value={}),
                  patch.object(runner, "_profiles", return_value=({}, {"login.json": b"secret-input"})),
                  patch.object(runner.stat, "S_ISSOCK", return_value=True),
                  patch.object(runner.shutil, "which", return_value="/mock/docker"),
                  patch.object(runner.Path, "home", return_value=root),
                  patch.object(runner.subprocess, "run", side_effect=invoke),
                  patch.object(runner.subprocess, "Popen", return_value=process)):
                result = runner._run(root)
            self.assertEqual(result["status"], "blocked" if fail else "verified")
            self.assertNotIn("secret-input", json.dumps(result))
            self.assertEqual(commands[-2:], [["rm", "-f", python], ["rm", "-f", dex]])
            process.terminate.assert_called_once()
