"""A real loopback listener, temporary credentials and independent host process."""
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import json
from pathlib import Path
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from pach_harness import envelopes
from pach_harness.host_adapter import VERSION
from pach_harness.journal import Journal
from pach_harness.store import Store

if __package__:
    from .test_dispatch_server import _certificates, _pin
else:
    from test_dispatch_server import _certificates, _pin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from api.client import Client
from pach_harness.tool_client import StepTransport, ToolClient
sys.path.pop(0)

SCOPE = dict(tenant="pilot", project="review", role="manager")
PEERS = {"manager": SCOPE, "child": SCOPE, "peer": SCOPE,
         "foreign": dict(SCOPE, tenant="other"), "observer": dict(SCOPE, role="observer")}


def call(name, /, **args):
    return dict(name=name, arguments=dict(args=args, reason="Review synthetic change."))


SPAWN = call("spawn_agent", name="Capacity", task="Check quota")


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL needed for ephemeral certificates")
class ToolServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.tls = Path(temporary.name)
        uris = {name: ["spiffe://pam.local/{tenant}/{project}/{role}".format(**scope)]
                for name, scope in PEERS.items()}
        _certificates(cls.tls, uris)
        for name in (*PEERS, "unknown"):
            folder = cls.tls / name
            folder.mkdir(mode=0o700)
            for src, dst in (("ca.crt", "ca.crt"), (name + ".crt", "tls.crt"), (name + ".key", "tls.key")):
                shutil.copyfile(cls.tls / src, folder / dst)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = self.root / "policy.json"
        self.grants = {name: dict(sha256=_pin(self.tls, name), **scope) for name, scope in PEERS.items()}
        self.allow(*PEERS)
        self.case = self.root / "case"
        self.config = self.root / "admission.json"
        self.actors = {"a1": _pin(self.tls, "manager"), "a2": _pin(self.tls, "child")}
        self.config.write_text(json.dumps(dict(schema=1, key="example", tenant="pilot", project="review",
                                               actors=self.actors, goal="Check capacity", budget=16)))
        self.config.chmod(0o600)

    def allow(self, *names):
        self.policy.write_text(json.dumps(dict(schema=1, principals=[self.grants[name] for name in names])))

    def command(self, create):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.endpoint = f"https://127.0.0.1:{sock.getsockname()[1]}"
        return [sys.executable, "-B", "-S", "-W", "error", "-m", "pach_harness.tool_service",
                "--endpoint", self.endpoint, "--case", self.case, "--admission", self.config,
                "--identity-policy", self.policy, "--tls-dir", self.tls] + (["--create"] if create else [])

    @contextmanager
    def server(self, *, create=False):
        with subprocess.Popen(self.command(create), cwd=ROOT, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
            try:
                self.assertTrue(select.select([server.stdout], [], [], 10)[0], "service did not start")
                line = server.stdout.readline()
                self.assertTrue(line, "service failed before readiness")
                self.run_id = json.loads(line)["run_id"]
                yield
            finally:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                        self.fail("listener did not stop")
                self.assertFalse(server.stderr.read())

    def host(self, actor="manager", *, run_id=None):
        return ToolClient(self.endpoint, self.tls / actor, run_id or self.run_id)

    def failure(self, code, host, ident="spawn", checkpoint=0, proposal=SPAWN):
        with self.assertRaises(envelopes.ManagerError) as caught:
            host.step(call_id=ident, checkpoint=checkpoint, call=proposal)
        self.assertEqual(caught.exception.code, code)

    def refused_restart(self):
        failed = subprocess.run(self.command(False), cwd=ROOT, capture_output=True, timeout=8)
        self.assertEqual((failed.returncode, failed.stdout), (1, b""))
        self.assertNotIn(str(self.case).encode(), failed.stderr)

    def refuse_changed_state(self, path, value):
        tree = self.case / "tree.db"
        original = tree.read_bytes()
        with closing(sqlite3.connect(tree)) as db, db:
            db.execute("UPDATE runs SET state=json_set(state,?,json(?))", (path, json.dumps(value)))
        self.refused_restart()
        tree.write_bytes(original)

    def test_cancelled_child_cannot_become_completed_without_receipt(self):
        with self.server(create=True):
            self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
            self.host("child").step(call_id="list", checkpoint=1, call=call("list_agents"))
            cancelled = self.host().step(call_id="cancel", checkpoint=2, call=call("cancel_agent", id="a2"))
            self.assertEqual(cancelled["data"]["outcome"]["result"]["status"], "cancelled")
        self.refuse_changed_state("$.agents[1].status", "completed")
        with self.server():
            result = self.host().step(call_id="finish", checkpoint=3, call=call("complete", result="PASS"))
            self.assertEqual(result["data"]["outcome"]["result"], {"status": "incomplete"})
        with self.server():
            self.assertTrue(self.run_id)

    def test_cancellation_must_cover_pending_descendants(self):
        config = json.loads(self.config.read_bytes())
        config["actors"]["a3"] = self.grants["peer"]["sha256"]
        self.config.write_text(json.dumps(config))
        with self.server(create=True):
            self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
            self.host("child").step(call_id="delegate", checkpoint=1,
                                    call=call("spawn_agent", name="Reviewer", task="Check receipt"))
            self.host("peer").step(call_id="list", checkpoint=2, call=call("list_agents"))
            self.host().step(call_id="cancel", checkpoint=3, call=call("cancel_agent", id="a2"))
        self.refuse_changed_state("$.agents[2].status", "running")
        self.refuse_changed_state("$.agents[2].status", "completed")
        with self.server():
            viewed = self.host().step(call_id="list-all", checkpoint=4, call=call("list_agents"))
            children = viewed["data"]["outcome"]["result"]["agents"]
            self.assertEqual([child["status"] for child in children], ["cancelled", "cancelled"])

    def test_artifact_and_job_handles_must_match_committed_turns(self):
        with self.server(create=True):
            self.host().step(call_id="put", checkpoint=0, call=call("pfs_put", path="note", content="HOLD"))
        self.refuse_changed_state("$.artifacts", [])
        with self.server():
            self.host().step(call_id="run", checkpoint=1,
                             call=call("pps_run", pipeline="review-notes", commit="c1"))
        for path, value in (("$.artifacts[0].agent_id", "a2"), ("$.artifacts[0].path", "/other"),
                            ("$.artifacts[0].digest", "a" * 64), ("$.artifacts[1].content", "altered"),
                            ("$.jobs", []), ("$.jobs[0].output_commit", "c1")):
            with self.subTest(path=path):
                self.refuse_changed_state(path, value)
        with self.server():
            job = self.host().step(call_id="inspect", checkpoint=2, call=call("pps_inspect", job="j1"))
            self.assertEqual(job["data"]["outcome"]["result"]["output_commit"], "c2")

    def test_independent_rollback_after_rejection_and_spawn_refuses_restart(self):
        with self.server(create=True):
            self.failure("tool_rejected", self.host(), "missing", 0, call("pfs_get", commit="c1"))
        files = [self.case / name for name in ("tree.db", "calls.db")]
        rejected = {path: path.read_bytes() for path in files}
        with self.server():
            self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
        for path in files:
            with self.subTest(rolled_back=path.name):
                original = path.read_bytes()
                path.write_bytes(rejected[path])
                self.refused_restart()
                path.write_bytes(original)
        with self.server():
            retry = self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
            self.assertEqual(retry["data"]["outcome"]["result"], {"id": "a2"})
            self.host("child").step(call_id="decision", checkpoint=1, call=call("complete", result="HOLD"))
        with self.server():
            self.host().step(call_id="finish", checkpoint=2, call=call("complete", result="HOLD"))

    def test_equal_length_unmatched_receipts_events_and_state_refuse_restart(self):
        with self.server(create=True):
            self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
            self.host("child").step(call_id="decision", checkpoint=1, call=call("complete", result="HOLD"))
        for name, sql in (
            ("calls", """UPDATE call_events SET receipt=json_set(receipt,'$.checkpoint',2)
                         WHERE status='completed' AND call_id='spawn'"""),
            ("calls", """UPDATE call_events SET receipt=json_set(receipt,'$.result.id','a3')
                         WHERE status='completed' AND call_id='spawn'"""),
            ("calls", "UPDATE call_events SET args_sha256='changed' WHERE call_id='spawn'"),
            ("calls", "UPDATE call_events SET actor='a2' WHERE call_id='spawn'"),
            ("tree", "UPDATE events SET payload=json_set(payload,'$.tool','pfs_get') WHERE seq=1"),
            ("tree", "UPDATE events SET seq=3 WHERE seq=2"),
            ("tree", "UPDATE runs SET state=json_remove(state,'$.agents[1]')"),
            ("tree", "UPDATE runs SET state=json_set(state,'$.agents[1].result','PASS')"),
            ("tree", "UPDATE runs SET state=json_set(state,'$.history.a2[0].args.result','PASS')"),
        ):
            with self.subTest(change=sql):
                path = self.case / (name + ".db")
                original = path.read_bytes()
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(sql)
                self.refused_restart()
                path.write_bytes(original)

    def test_lost_spawn_restart_retry_child_and_revoked_cached_read(self):
        deliveries = []
        with self.server(create=True):
            original = self.run_id
            transport = StepTransport(self.endpoint, self.tls / "manager")

            def drop_after_commit(path, request):
                # Drop the response at the transport boundary before the generated client sees it.
                status, wire = transport(path, request)
                self.assertEqual(status, 200)
                deliveries.append(json.loads(wire)["delivery_id"])
                raise TimeoutError("lost response")

            data = dict(run_id=original, version=VERSION, checkpoint=0, call=SPAWN)
            with self.assertRaises(TimeoutError):
                Client(drop_after_commit).step(call_id="spawn", data=data)

        with self.server():
            self.assertEqual(original, self.run_id)
            parent, child = self.host(), self.host("child")
            reply = parent.step(call_id="spawn", checkpoint=0, call=SPAWN)
            deliveries.append(reply["delivery_id"])
            self.assertEqual(reply["data"]["outcome"]["result"], {"id": "a2"})
            self.assertEqual(len(set(deliveries)), 2)
            with closing(Store(self.case / "tree.db")) as store:
                version, state = store.load(original)
                self.assertEqual((version, len(state["agents"])), (1, 2))
            with closing(Journal(self.case / "calls.db")) as journal:
                events = journal.events("pilot", original)
                self.assertEqual([e["status"] for e in events], ["intent", "completed", "cached"])
                self.assertEqual({e["actor"] for e in events}, {"a1"})
                self.assertEqual(len({e["delivery_id"] for e in events}), 2)
            self.failure("conflict", parent, proposal=call("spawn_agent", name="Changed", task="Altered"))
            self.failure("permission_denied", parent, "wrong-owner", 1, call("complete", result="Forged"))
            child.step(call_id="report", checkpoint=1, call=call("pfs_put", path="review.md", content="HOLD"))
            parent.step(call_id="wait", checkpoint=2, call=call("wait_agent", id="a2"))
            child.step(call_id="decision", checkpoint=3, call=call("complete", result="HOLD"))
            read = parent.step(call_id="read", checkpoint=4, call=call("pfs_get", commit="c1"))
            self.assertEqual(read["data"]["outcome"]["result"]["content"], "HOLD")
            parent.step(call_id="finish", checkpoint=5, call=call("complete", result="HOLD"))
            self.allow("child")
            self.failure("permission_denied", parent)
            self.failure("permission_denied", parent, "read", 4, call("pfs_get", commit="c1"))
        with closing(Journal(self.case / "calls.db")) as journal:
            events = journal.events("pilot", original)
            self.assertEqual(sum(e["status"] == "cached" for e in events), 1)

    def test_scope_actor_map_and_raw_overrides(self):
        with self.server(create=True):
            for actor in ("foreign", "peer", "unknown", "observer", "child"):
                with self.subTest(actor=actor):
                    self.failure("permission_denied", self.host(actor))
            self.failure("permission_denied", self.host(run_id="foreign-run"))
            body = dict(version=envelopes.VERSION, operation="step", call_id="spawn",
                        data=dict(run_id=self.run_id, version=VERSION, checkpoint=0, call=SPAWN))
            transport = StepTransport(self.endpoint, self.tls / "manager")
            for bad in (dict(body, actor="a2"), dict(body, tenant="other"), dict(body, delivery_id="a" * 32),
                        dict(body, data=dict(body["data"], project="foreign"))):
                status, error = transport("/manager/v1/step", json.dumps(bad).encode())
                self.assertEqual((status, json.loads(error)["code"]), (400, "invalid_request"))
            with self.assertRaises(envelopes.ProtocolError):
                transport("/manager/v1/action", b"{}")
            with closing(Journal(self.case / "calls.db")) as journal:
                self.assertEqual(journal.events("pilot", self.run_id), [])
            self.failure("tool_rejected", self.host(), "unknown-file", 0, call("pfs_get", commit="c1"))

    def test_restart_without_reading_any_response_bytes(self):
        with self.server(create=True):
            transport = StepTransport(self.endpoint, self.tls / "manager")
            connection = HTTPSConnection("127.0.0.1", transport.port, context=transport.context, timeout=5)
            self.addCleanup(connection.close)
            request = dict(version=envelopes.VERSION, operation="step", call_id="spawn",
                           data=dict(run_id=self.run_id, version=VERSION, checkpoint=0, call=SPAWN))
            connection.request("POST", "/manager/v1/step", body=json.dumps(request).encode(),
                               headers={"Content-Type": "application/json"})
            # Observe durable completion from a separate connection without ever calling getresponse().
            with closing(Journal(self.case / "calls.db")) as journal:
                until = time.monotonic() + 5
                while not any(e["status"] == "completed" for e in journal.events("pilot", self.run_id)):
                    self.assertLess(time.monotonic(), until, "spawn failed to commit")
                    time.sleep(0.01)
        connection.close()
        with self.server():
            result = self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
            self.assertEqual(result["data"]["outcome"]["result"], {"id": "a2"})
            with closing(Journal(self.case / "calls.db")) as journal:
                entries = journal.events("pilot", self.run_id)
                self.assertEqual([e["status"] for e in entries], ["intent", "completed", "cached"])
                self.assertEqual(len({e["delivery_id"] for e in entries}), 2)
            with closing(Store(self.case / "tree.db")) as tree:
                self.assertEqual(len(tree.load(self.run_id)[1]["agents"]), 2)

    def test_unresolved_delivery_stays_on_hold_after_restart(self):
        with self.server(create=True):
            original = self.run_id

        def interrupted():
            raise TimeoutError

        binding = dict(version=VERSION, checkpoint=0, project="review", tool="spawn_agent", **SPAWN["arguments"])
        with closing(Journal(self.case / "calls.db")) as journal:
            with self.assertRaises(RuntimeError):
                journal.invoke("pilot", original, "a1", "spawn", "spawn_agent", binding, interrupted)
        with self.server():
            self.failure("outcome_unknown", self.host())
        with closing(Journal(self.case / "calls.db")) as journal:
            entries = journal.events("pilot", original)
            self.assertEqual([e["status"] for e in entries], ["intent", "unknown", "blocked"])
        with closing(Store(self.case / "tree.db")) as tree:
            self.assertEqual(tree.events(original), [])

    def test_changed_admission_or_missing_journal_blocks_restart(self):
        with self.server(create=True):
            self.host().step(call_id="spawn", checkpoint=0, call=SPAWN)
        original = self.config.read_bytes()
        changed = json.loads(original)
        changed["actors"]["a2"] = self.grants["peer"]["sha256"]
        self.config.write_text(json.dumps(changed))
        for issue in ("remapped", "missing"):
            if issue == "missing":
                self.config.write_bytes(original)
                (self.case / "calls.db").unlink()
            self.refused_restart()
