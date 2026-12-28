"""Exercise MCP calls through the scheduler and fixed transform with a synthetic pachctl."""
from hashlib import sha256
import json
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch

from pach_harness import platform_client as client, platform_model as model, platform_service as service
from pach_harness.chat_pps import ChatPPS, PipelineError
from test_platform_probe import InspectablePachctl
from test_platform_service import FakeJournal, receipt


PIPELINE = dict(name="daily", input_repo="incoming", kind="record")
TASK = dict(pipeline="daily", conversation="test", request_id="turn-1", message="public π")


class NativeTools(unittest.TestCase):
    def setUp(self):
        self.cli = InspectablePachctl()
        self.commands = self.enterContext(patch("subprocess.run", side_effect=self.cli))
        self.pps = ChatPPS(Path("/bin/pachctl"), Path("/test/config"))
        self.db = FakeJournal()
        self.audit = []
        self.restart()
        self.host = client.Host(self.request)

    def restart(self):
        self.manager = service.Manager(self.db, self.pps)
        self.addCleanup(self.manager.pool.shutdown)
        self.manager.worker("/claim", {"available": False})

    def request(self, path, body):
        if path == "/audit":
            self.audit.append(body)
            return self.manager.audit(body)
        self.assertEqual(path, "/api")
        try:
            return self.manager.api(model.CLIENT, **body)
        except model.Rejected as exc:
            return {"error": str(exc)}

    def call(self, action, *, failed=False, **args):
        count = len(self.audit)
        name = "pachyderm_" + action
        result = self.host.call_tool(name, args)
        self.assertEqual(len(self.audit), count + 1)
        self.assertEqual(self.audit[-1]["tool"], name)
        self.assertEqual(self.audit[-1]["outcome"], "error" if failed else "success", result)
        self.assertNotIn("_identity", json.dumps(result))
        self.assertNotIn("_repo_id", json.dumps(result))
        self.assertNotIn("_definition", json.dumps(result))
        return result

    def plan(self):
        return self.manager.change(self.manager.plan)

    def perform(self, action):
        operation, = self.plan()
        self.assertEqual(operation[1], action)
        self.manager.perform(*operation)

    def deploy(self, **options):
        self.assertEqual(self.call("create_repo", name="incoming")["status"], "creating")
        self.perform("create_repo")
        repo, = self.call("list_repos", name="incoming")["repos"]
        self.assertEqual(repo["status"], "ready")
        self.call("create_pipeline", **dict(PIPELINE, **options))
        self.perform("deploy")
        info, = self.call("list_pipelines", pipeline="daily")["pipelines"]
        self.assertEqual(info["status"], "deployed")
        self.assertEqual(info["input_repo"], "incoming")
        bound, = self.call("list_repos", name="incoming")["repos"]
        self.assertEqual((bound["status"], bound["pipeline"]), ("bound", "daily"))

    def test_full_creation_job_verification_and_redelivery(self):
        state = self.call("state")
        self.assertTrue(state["native_creation"] and state["native_reads"])
        self.deploy()
        self.assertEqual(self.call("inspect_pipeline", pipeline="daily")["project"], "pam-chat")
        self.assertEqual(self.call("list_repos", name="daily")["repos"][0]["role"], "output")
        self.restart()
        self.call("create_repo", name="incoming")
        self.call("create_pipeline", **PIPELINE)
        self.assertEqual(self.plan(), [])
        self.assertEqual(self.cli.writes, [("create", "repo"), ("create", "pipeline")])

        commits = set()
        for request in ("one", "two"):
            args = dict(TASK, request_id=request)
            run = self.call("create_job", **args)
            self.assertIsNone(run["job"])
            self.assertEqual(run["status"], "queued")
            key = dict(id=run["id"], step="job")
            self.call("inspect_job", failed=True, **key)
            operation, = self.plan()
            packet = operation[2]["_packet"]
            result = receipt(packet, TASK["message"])
            with patch("test_platform_pps.RESULT", result):
                self.manager.perform(*operation)
            job, = self.call("list_jobs", id=run["id"], pipeline="daily")["jobs"]
            commit = job["commit"]
            self.assertNotIn(commit, commits)
            commits.add(commit)
            self.assertEqual(job["job"], commit)
            native = self.call("inspect_job", **key)
            self.assertEqual(native["state"], "JOB_SUCCESS")
            self.assertEqual(native["manager_status"], "executing")
            self.call("get_file", filename="output.txt", failed=True, **key)
            self.assertEqual(self.call("list_files", **key)["files"], [])
            data = self.cli.files["incoming@" + commit + ":/turn.json"]
            self.manager.datum(dict(attempt_id=job["attempt_id"], pipeline="daily", commit=commit,
                                    input_sha256=sha256(data).hexdigest()))
            claim = self.manager.worker("/claim", {"available": True})
            self.manager.worker("/complete", dict(lease=claim["lease"], attempt_id=job["attempt_id"], result=result))
            self.perform("verify")
            self.assertEqual(self.plan(), [])
            self.assertEqual(self.call("create_job", **args)["job"], commit)
            graph = self.call("dag", conversation="test", id=run["id"])
            self.assertEqual(graph["nodes"]["job"]["commit"], commit)
            self.assertEqual(graph["status"], "completed")
            native = self.call("inspect_commit", **key)
            self.assertEqual(native["direct_provenance"][0]["repo"], "incoming")
            files = self.call("list_files", **key)["files"]
            self.assertEqual(len(files), 3)
            for file in files:
                live = self.call("get_file", **key, filename=file["filename"])
                self.assertEqual(file["sha256"], live["sha256"])
                self.assertEqual(live["commit"], commit)
                self.assertEqual(self.audit[-1]["run_id"], run["id"])
            self.cli.files[f"daily@{commit}:/output.txt"] = b"wrong content"
            self.call("get_file", filename="output.txt", failed=True, **key)
        self.assertEqual(self.cli.writes.count(("start", "commit")), 2)
        self.assertEqual(self.cli.writes.count(("finish", "commit")), 2)
        self.assertNotIn(TASK["message"], json.dumps(self.audit))

    def test_only_failed_preflight_permits_a_new_write(self):
        self.call("create_repo", name="incoming")
        with patch.object(self.pps, "_call", side_effect=PipelineError("offline")):
            self.perform("create_repo")
        self.assertEqual(self.call("list_repos")["repos"][0]["status"], "preflight_failed")
        self.assertFalse(self.cli.writes)
        self.restart()
        self.deploy()
        self.assertEqual(self.cli.writes.count(("create", "repo")), 1)

    def test_views_bound_the_wire_response_and_reject_unscoped_queries(self):
        self.deploy()
        run = self.call("create_job", **TASK)
        self.manager.state["runs"][0]["message"] = "unrelated" * (2 << 20)
        for action, args in [("overview", {}), ("list_repos", {}), ("list_pipelines", {}),
                             ("list_jobs", {"id": run["id"]}), ("dag", {"conversation": "test"}),
                             ("preview_run", {"conversation": "test"})]:
            response = self.manager.api(model.CLIENT, action, args)
            self.assertLess(client._size(response), client._MAX)
            self.assertNotIn("unrelated", json.dumps(response))
            self.assertRaises(model.Rejected, self.manager.api, "intruder", action, args)
            self.assertRaises(model.Rejected, self.manager.api, model.CLIENT, action, dict(args, project="other"))
        self.assertRaises(model.Rejected, self.manager.api, model.CLIENT, "list_jobs", {"offset": -1})

    def test_restart_reconciles_both_sides_of_repo_write_without_replay(self):
        for name, reached in (("done", True), ("unclear", False)):
            self.call("create_repo", name=name)
            operation, = self.plan()
            self.assertEqual(self.plan(), [])
            if reached:
                service.provision_input(self.pps, name, operation[2]["_identity"], create=True)
            self.restart()
            self.perform("check_repo")
            repo, = self.call("list_repos", name=name)["repos"]
            self.assertEqual(repo["status"], "ready" if reached else "unconfirmed")
            if not reached:
                self.call("create_repo", name=name)
                with patch.object(self.pps, "_call", side_effect=PipelineError("offline")):
                    self.perform("check_repo")
                self.assertEqual(self.call("list_repos", name=name)["repos"][0]["status"], "unconfirmed")
                self.call("create_repo", name=name)
                self.perform("check_repo")
                self.call("create_pipeline", failed=True, **dict(PIPELINE, input_repo=name))
        self.assertEqual(self.cli.writes, [("create", "repo")])

    def test_approval_and_native_read_boundaries(self):
        self.deploy(approval=True)
        run = self.call("create_job", **TASK)
        self.assertEqual(run["status"], "awaiting_approval")
        self.assertEqual(self.plan(), [])
        self.commands.reset_mock()
        for tool, args in (
            ("inspect_pipeline", {"pipeline": "foreign"}),
            ("inspect_pipeline", {"pipeline": "daily", "project": "other"}),
            ("create_job", dict(TASK, transform="ignored")),
            ("get_file", dict(id=run["id"], step="job", filename="../secret")),
            ("inspect_commit", dict(id=run["id"], step="job"))):
            self.call(tool, failed=True, **args)
        for actor, args in (("intruder", {"pipeline": "daily"}), (model.CLIENT, {"pipeline": "daily", "user": "me"})):
            self.assertRaises(model.Rejected, self.manager.api, actor, "inspect_pipeline", args)
        self.commands.assert_not_called()
        self.assertEqual(self.call("dag", conversation="test")["nodes"]["job"]["wait_reason"], "human_approval")
        self.call("preview_run", conversation="test")
        self.assertEqual(len(self.manager.state["runs"]), 1)

    def test_live_probe_does_not_lock_scheduler(self):
        self.deploy()
        def probe(*args):
            thread = Thread(target=self.manager.worker, args=("/claim", {"available": False}))
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            return {}
        with patch.object(service.platform_probe, "read", side_effect=probe):
            self.call("inspect_pipeline", pipeline="daily")

    def test_pagination_deduplication_and_legacy_capabilities(self):
        old = client.Host(lambda path, body: {} if path == "/audit" else {"error": "Unknown Manager action."})
        self.assertIn("Upgrade", old.call_tool("pachyderm_create_repo", {"name": "test"})["error"])
        for i in range(26):
            self.call("create_repo", name=f"input-{i}")
        first = self.call("list_repos")
        self.assertEqual(len(first["repos"]), 20)
        second = self.call("list_repos", offset=first["next_offset"])
        self.assertEqual(len(second["repos"]), 20)
        last = self.call("list_repos", offset=second["next_offset"])
        self.assertNotIn("next_offset", last)
        self.assertEqual(len({r["name"] for r in first["repos"] + second["repos"] + last["repos"]}), 42)
        run = self.call("run", conversation="retry-test", request_id="initial", message="data",
                        steps=[dict(name="first", agent="record"), dict(name="last", agent="profile")])
        entry = self.manager.state["runs"][0]
        entry.update(status="completed")
        for key, node in entry["nodes"].items():
            node.update(status="completed", verified=True, text="ok", commit=("a" if key == "first" else "b") * 32)
        self.call("retry", id=run["id"], request_id="retry", step="last")
        self.assertEqual(len(self.call("list_jobs", conversation="retry-test")["jobs"]), 2)
