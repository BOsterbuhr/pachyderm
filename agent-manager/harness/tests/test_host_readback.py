"""Read the real host-step exports with an offline cluster and synthetic robots."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import sqlite3
import unittest
from unittest.mock import patch

from pach_harness import host_readback as reader, host_step
from pach_harness.live_pach import LivePach, PachError, _encode, _sha

if __package__:
    from . import test_host_step as fixture, test_live_pach as native
else:
    import test_host_step as fixture
    import test_live_pach as native


class ReadbackTests(unittest.TestCase):
    def setUp(self):
        host = self.host = fixture.HostTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        host.offline()
        self.case = host.case
        self.cluster = host.cluster
        self.args = ["--runtime", str(host.root), "--project", host.project]

    def finish(self, *, free=400, calls=None):
        verdict = "PASS" if free == 600 else "HOLD"
        result, _ = self.host.drive(calls or [
            fixture.call("spawn_agent", name="Capacity", task="Check quota"),
            fixture.call("complete", result=verdict),
            fixture.call("pfs_put", path="/report.md", content=verdict + ". Synthetic report"),
            fixture.call("pps_run", pipeline="review-notes", commit="c1"),
            fixture.call("pps_inspect", job="j1"),
            fixture.call("pfs_get", commit="c2"),
            fixture.call("complete", result=verdict + ". No deployment.")], free=free)
        self.assertEqual(result["status"], "completed")
        self.host.principals.clear()
        self.host.read.reset_mock()
        self.host.stop.reset_mock()
        self.cluster.commands.clear()
        self.pipeline = dict(stopped=True, state="PIPELINE_PAUSED")
        self.times = dict(started="2026-01-01T00:00:00.123456001Z",
                          finished="2026-01-01T00:00:00.123456002Z")
        original = LivePach._cmd.side_effect

        def transport(*args, **kwargs):
            self.assertTrue(reader.Observer._allowed(args))
            self.assertFalse(kwargs.get("data"))
            raw = original(*args, **kwargs)
            if args[:2] == ("inspect", "pipeline"):
                return _encode(json.loads(raw) | self.pipeline)
            if args[:2] == ("wait", "job"):
                job = json.loads(raw)
                del job["finished"]  # The base cluster fixture uses a placeholder.
                return _encode(job | self.times)
            return raw

        LivePach._cmd.side_effect = transport
        snapshot = json.loads((self.case / "snapshot.json").read_bytes())
        self.job = snapshot["jobs"][0]["id"]
        self.source = snapshot["jobs"][0]["source_commit"]

    def cli(self, success=False):
        with redirect_stdout(StringIO()) as out:
            code = reader.main(self.args)
        self.assertEqual(code, 0 if success else 1)
        result = json.loads(out.getvalue())
        if not success:
            self.assertEqual(result, dict(status="hold", reason="host_or_native_readback_unverified"))
        return result

    def test_complete_case_reads_all_pins_with_a_fresh_scoped_reader(self):
        self.finish(free=600)

        def files():
            return {p.name: _sha(p.read_bytes()) for p in self.case.iterdir()}

        before = files()
        turns = len(self.host.guest.packets)
        with patch.object(host_step, "_session", wraps=host_step._session) as session:
            result = self.cli(True)
        session.assert_called_once_with(self.host.root.resolve(), self.host.project, "a" * 32, "readback",
                                        {"evidence-a1", "tasks", "review-notes"})
        self.assertEqual(result, dict(status="verified", project=self.host.project, reports=1,
                                      jobs=1, spec_commit=native.SPEC, pipeline_version=1,
                                      job_times=[dict(job=self.job, job_started_utc=self.times["started"],
                                                      job_finished_utc=self.times["finished"])],
                                      stopped=True, matched=True, session_revoked=True,
                                      target_effect="unknown"))
        self.assertEqual(self.cluster.commands.count(("get", "file")), 3)
        self.assertEqual(self.cluster.commands.count(("wait", "job")), 1)
        self.assertEqual(self.host.principals, ["issue", "revoke"])
        self.host.read.assert_not_called()
        self.host.stop.assert_not_called()
        self.assertEqual(len(self.host.guest.packets), turns)
        self.assertEqual(files(), before)

    def test_two_writers_allow_parent_read_and_deny_reversed_access(self):
        call = fixture.call
        self.finish(calls=[
            call("spawn_agent", name="Capacity", task="Check"), call("complete", result="HOLD"),
            call("spawn_agent", name="Second", task="Check"), call("complete", result="Done"),
            call("spawn_agent", name="Third", task="Report"),
            call("pfs_put", path="/report.md", content="Child report"),
            call("pfs_put", path="/report.md", content="HOLD. Parent report"),
            call("pfs_get", commit="c1"), call("list_agents"),
            call("pps_run", pipeline="review-notes", commit="c1"),
            call("pfs_get", commit="c3"), call("complete", result="Done"),
            call("pps_run", pipeline="review-notes", commit="c2"),
            call("pps_inspect", job="j1"), call("complete", result="HOLD. Checked")])
        result = self.cli(True)
        self.assertEqual((result["reports"], result["jobs"]), (2, 2))
        jobs = json.loads((self.case / "snapshot.json").read_bytes())["jobs"]
        self.assertEqual([row["job"] for row in result["job_times"]], [j["id"] for j in jobs])
        with closing(sqlite3.connect(self.case / "tree.db")) as db, db:
            state = json.loads(db.execute("SELECT state FROM runs").fetchone()[0])
            read = next(c for c in state["history"]["a4"] if c["tool"] == "pfs_get")
            parent = state["artifacts"][1]
            read.update(args={"commit": parent["commit"]}, result=parent)
            db.execute("UPDATE runs SET state=?", (json.dumps(state),))
        self.cli()
        self.assertEqual(self.host.principals, ["issue", "revoke"])

    def test_absent_or_foreign_output_and_changed_bytes_hold_and_revoke(self):
        self.finish()
        output = "review-notes@" + self.job
        foreign = native.ref("review-notes", self.job)
        foreign["repo"]["project"] = {"name": "pam-tree-deadbeef01"}
        with patch.dict(self.cluster.files):
            del self.cluster.files[output]
            self.cli()
        with patch.dict(self.cluster.output_changes, commit=foreign):
            self.cli()
        with patch.dict(self.cluster.job_changes, output_commit=foreign):
            self.cli()
        for key in ("evidence-a1@" + self.source, "tasks@" + self.job, output):
            path, raw = self.cluster.files[key]
            with patch.dict(self.cluster.files, {key: (path, b"!" + raw[1:])}):
                self.cli()
        self.assertEqual(self.host.principals, ["issue", "revoke"] * 6)

    def test_unfinished_pipeline_drift_and_incomplete_jobs(self):
        self.finish()
        for bad in (dict(stopped=False), dict(stopped=1), dict(state="PIPELINE_RUNNING"),
                    dict(version="2"), dict(effective_spec_json="{}"),
                    dict(spec_commit=native.ref("review-notes", "b" * 32, "spec"))):
            with self.subTest(pipeline=bad), patch.dict(self.pipeline, bad):
                self.cli()
        for bad in (dict(data_skipped="1"), dict(pipeline_version="2"), dict(state="JOB_FAILURE")):
            with self.subTest(job=bad), patch.dict(self.cluster.job_changes, bad):
                self.cli()
        with patch.dict(self.cluster.output_changes, direct_provenance=[]):
            self.cli()
        self.host.stop.assert_not_called()

    def test_missing_malformed_non_utc_or_nonpositive_job_interval_holds(self):
        self.finish()
        begin, end = self.times["started"], self.times["finished"]
        for bad in (dict(started=begin), dict(finished=end), dict(started=end, finished=begin),
                    dict(started=begin, finished=begin), dict(started=True, finished=end),
                    dict(started=begin[:-1], finished=end),
                    dict(started="2025-12-31T20:00:00-03:00", finished=end),
                    dict(started="2025-02-30T00:00:00Z", finished=end),
                    dict(started=begin, finished="2026-01-01T00:00:01.1234567890Z")):
            with self.subTest(bad=bad), patch.dict(self.times, bad, clear=True):
                self.cli()
        self.times.update(started="2025-12-31T23:59:59+00:00", finished="2026-01-01T00:00:00Z")
        self.assertEqual(self.cli(True)["job_times"][0]["job_started_utc"], self.times["started"])

    def test_incomplete_case_and_untrusted_pins_never_open_reader(self):
        self.finish()
        for name, bad in (("host.json", dict(free_m=600)), ("host.json", dict(spec="b"*32)),
                          ("host.json", dict(deployment="other")), ("host.json", dict(validator="0"*64)),
                          ("native-tree.json", dict(project="pam-tree-aabbccddee")),
                          ("snapshot.json", dict(jobs=[])), ("binding-003.json", dict(actor="a2")),
                          ("binding-004.json", dict(turn=3))):
            path = self.case / name
            original = path.read_bytes()
            path.write_bytes(_encode(json.loads(original) | bad))
            self.cli()
            path.write_bytes(original)
        for name in ("host.json", "tree.db", "snapshot.json", "binding-004.json", "calls.json", "calls.db"):
            path = self.case / name
            moved = path.rename(self.case / "aside")
            self.cli()
            moved.rename(path)
        (self.case / "binding-008.json").symlink_to(self.case / "binding-003.json")
        self.cli()
        self.assertEqual(self.host.principals, [])

    def test_changed_actor_permission_or_hidden_read_handle_is_rejected(self):
        self.finish()
        with patch.object(host_step, "_WRITERS", {"a4", "a6"}):
            self.cli()
        with closing(sqlite3.connect(self.case / "tree.db")) as db, db:
            state = json.loads(db.execute("SELECT state FROM runs").fetchone()[0])
            read = next(c for c in state["history"]["a1"] if c["tool"] == "pfs_get")
            read["args"]["commit"] = "b" * 32
            db.execute("UPDATE runs SET state=?", (json.dumps(state),))
        self.cli()
        self.assertEqual(self.host.principals, [])

    def test_missing_journal_outcome_and_session_failure_do_not_report_success(self):
        self.finish()
        with patch.object(host_step.native_pilot, "_grant", side_effect=PachError("private failure")):
            self.cli()
        self.assertEqual(self.host.principals, ["issue", "revoke"])
        with closing(sqlite3.connect(self.case / "calls.db")) as db, db:
            db.execute("UPDATE call_events SET receipt='{}' WHERE call_id='4/wait' AND status='completed'")
        self.cli()
        with closing(sqlite3.connect(self.case / "calls.db")) as db, db:
            db.execute("DELETE FROM call_events WHERE call_id='4/wait' AND status='completed'")
        self.cli()
        self.assertEqual(self.host.principals, ["issue", "revoke"])

    def test_no_report_or_job_has_no_verified_lineage(self):
        self.host.drive([fixture.call("complete", result="No review performed.")])
        with patch.object(host_step, "_session") as session:
            self.cli()
        session.assert_not_called()
