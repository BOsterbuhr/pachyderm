"""Synthetic Secret projection, loopback mTLS and mocked native checks."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
import json
from pathlib import Path
import shutil
import ssl
import stat
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from pach_harness import console_pod as pod, local_login, native_review, pach_auth
from pach_harness.dispatch_demo import certificates
from pach_harness.store import Store


TREE = json.loads((Path(__file__).resolve().parents[2] / "evidence/native-tree.json").read_bytes())


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required for ephemeral certificates")
class PodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        cls.pin = certificates(cls.tls, pod._PROJECT, principals={
            "proxy": ("synthetic", pod._PROJECT, "observer")})["proxy"]

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = base / "input"
        self.generation = gen = self.source / "..generation"
        gen.mkdir(parents=True)
        (self.source / "..data").symlink_to(gen.name)
        self.scratch = base / "scratch"
        self.scratch.mkdir()
        self.scratch.chmod(0o2700)
        for key in ("tls.key", "tls.crt", "ca.crt"):
            shutil.copyfile(self.tls / "service" / key, gen / key)
        shutil.copyfile(self.tls / "proxy/tls.crt", gen / "proxy.crt")
        attrs = dict(tenant="synthetic", role="observer", project=pod._PROJECT)
        user = "user:reviewer@pam.local"
        principal = dict(subject=user, principal=user, **attrs)
        self.cluster = dict(namespace=local_login.SCOPE, deployment_id="f" * 32, id="pilot")
        for key, data in (
            ("cluster", self.cluster),
            ("review", dict(schema=1, principals=[principal], revoked=[])),
            ("policy", dict(schema=1, principals=[dict(sha256=self.pin, **attrs)])),
        ):
            (gen / f"{key}.json").write_text(json.dumps(data))
        state = {k: v for k, v in TREE.items() if k not in ("run_id", "events")}
        with closing(Store(gen / "tree.db")) as store:
            run = store.create("case", dict(profile=dict(pilot=pod._PROJECT)), state)
            for i, event in enumerate(TREE["events"]):
                store.commit(run, i, state, {k: v for k, v in event.items() if k not in ("seq", "at")})
        for item in gen.iterdir():
            item.chmod(0o440)
            (self.source / item.name).symlink_to(Path("..data") / item.name)

    def relay(self):
        return pod._relay(self.source, self.scratch, 0)

    def request(self, server, status, token="1" * 32):
        context = ssl.create_default_context(cafile=self.tls / "ca.crt")
        context.load_cert_chain(self.tls / "proxy/tls.crt", self.tls / "proxy/tls.key")
        with closing(HTTPSConnection(*server.server_address, context=context, timeout=5)) as conn:
            conn.request("GET", "/snapshot", headers={"authn-token": token})
            with conn.getresponse() as response:
                self.assertEqual(response.status, status)
                body = response.read()
                self.assertNotIn(token.encode(), body)
                return json.loads(body)

    def read(self, cli, *args, token=None):
        self.assertEqual(cli, Path("/usr/local/bin/pachctl"))
        if args == ("inspect", "cluster", "--raw"):
            return json.dumps(self.cluster)
        self.assertEqual(args, ("auth", "whoami"))
        if token:
            name = "reviewer" if token == "1" * 32 else "peer"
            expiry = datetime.now(timezone.utc) + timedelta(hours=1)
            return f'You are "user:{name}@pam.local"\nsession expires: {expiry:%d %b %y %H:%M UTC}\n'

    def test_projection_authorizes_current_grants_only(self):
        workstation = self.enterContext(patch.object(local_login, "PilotCluster"))
        profiles = self.enterContext(patch.object(local_login, "_session"))
        self.enterContext(patch.object(pach_auth, "_read", self.read))
        self.enterContext(patch.object(native_review, "_read", self.read))
        grants = self.enterContext(patch.object(native_review, "_grants"))
        with self.relay() as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            self.assertTrue(server.console_proxy)
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                view = self.request(server, 200)
                self.assertEqual([len(view[k]) for k in ("agents", "events", "jobs", "artifacts")],
                                 [6, 26, 3, 6])
                self.assertTrue(all("content" not in row for row in view["artifacts"]))
                self.request(server, 403, "2" * 32)
                grants.side_effect = PermissionError
                self.request(server, 403)
                grants.side_effect = None
                self.cluster["id"] = "different-cluster"
                self.request(server, 403)
                self.cluster["id"] = "pilot"
                self.request(server, 200)
                (self.source / "..data").unlink()
                (self.source / "..other").mkdir()
                (self.source / "..data").symlink_to("..other")
                self.request(server, 403)
            finally:
                server.shutdown()
                thread.join(3)
        self.assertFalse(list(self.scratch.iterdir()))
        workstation.assert_not_called()
        profiles.assert_not_called()

    def test_only_private_inputs_are_copied_and_restart_uses_fresh_directory(self):
        stale = self.scratch / "old"
        stale.mkdir()
        for _ in range(2):
            with self.relay() as server:
                root = server._runtime
                self.assertNotEqual(root, stale)
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                files = [p for p in root.rglob("*") if p.is_file()]
                self.assertEqual({p.name for p in files},
                                 {"tree.db", "policy.json", "cluster.json", pod._PROJECT + "-review.json"})
                self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files))
            self.assertFalse(root.exists())
            self.assertTrue(stale.exists())

    def test_deny_unexpected_input_and_unsafe_projection(self):
        unexpected = self.generation / "admin.json"
        unexpected.touch()
        with self.assertRaises(ValueError), self.relay():
            pass
        unexpected.unlink()
        key = self.generation / "tls.key"
        key.chmod(0o644)
        with self.assertRaises(ValueError), self.relay():
            pass
        key.unlink()
        key.symlink_to(self.tls / "service/tls.key")
        with self.assertRaises(ValueError), self.relay():
            pass
