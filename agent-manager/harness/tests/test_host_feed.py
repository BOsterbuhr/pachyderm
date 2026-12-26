"""Two-agent observer tests with an offline host tree and fake native transport."""

from contextlib import closing, nullcontext, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pach_harness import host_step as host, native_console as console, native_review as review
from pach_harness.pach_auth import Blocked
from pach_harness.review_feed import ReviewFeed

if __package__:
    from . import test_live_pach as fixture
    from .test_host_step import Guest, call
else:
    import test_live_pach as fixture
    from test_host_step import Guest, call


PROJECT = "pam-tree-123456abcd"
REPOS = ("review-notes", "tasks", "evidence-a1")
USER = "user:reviewer@pam.local"
TOKEN = "a" * 32


class HostFeedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.case = self.root / PROJECT
        self.case.mkdir(mode=0o700)
        native = self.root / "native"
        native.mkdir(mode=0o700)
        self.db = self.case / "tree.db"
        self.policy = native / (PROJECT + "-review.json")
        self.policy.touch(mode=0o600)
        self.mapping = dict(subject=USER, principal=USER, role="observer",
                            tenant="synthetic", project=PROJECT)
        self.grant()
        self.repos, self.checked, self.readable = REPOS, [], None
        self.enterContext(patch.object(console.local_login, "PilotCluster"))
        self.enterContext(patch.object(console.local_login, "_cluster"))
        self.enterContext(patch.object(console.local_login, "_session", return_value=TOKEN))
        self.enterContext(patch.object(console.native_pilot, "_private", return_value={"deployment_id": "test"}))
        self.enterContext(patch.object(console.pach_auth, "_read"))
        self.enterContext(patch.object(review, "_read", side_effect=self.native))
        self.reviewer = review.NativeReviewer("cli", {}, self.policy, host_step=True)

    def grant(self, **changes):
        self.policy.write_text(json.dumps(dict(schema=1, principals=[self.mapping | changes], revoked=[])))

    def native(self, cli, *args, token):
        self.assertEqual(token, TOKEN)
        ref = dict(name=PROJECT)
        if args == ("auth", "whoami"):
            return f'You are "{USER}"\nsession expires: 01 Jan 60 00:00 UTC\n'
        if args == ("inspect", "project", PROJECT, "--raw"):
            return json.dumps(dict(project=ref, auth_info=dict(roles=["projectViewer"],
                                                               permissions=["PROJECT_LIST_REPO"])))
        if args == ("list", "repo", "--project", PROJECT, "--raw"):
            return "\n".join(json.dumps(dict(repo=dict(name=r, type="user", project=ref)))
                             for r in self.repos)
        name = args[2]
        self.assertEqual(args, ("inspect", "repo", name, "--project", PROJECT, "--raw"))
        self.checked.append(name)
        grants = {"permissions": ["REPO_READ"]} if name == self.readable else {}
        return json.dumps(dict(repo=dict(name=name, type="user", project=ref), auth_info=grants))

    def build(self, quota):
        self.enterContext(patch.object(fixture, "PROJECT", PROJECT))
        self.enterContext(patch.dict(fixture.PIPELINE, project=dict(name=PROJECT)))
        pach = host.LivePach(fixture.ENDPOINT, project=PROJECT, image=host.TRANSFORM)
        pach._cmd = fixture.Cluster()
        pach.provision()
        self.store = self.enterContext(closing(host.Store(self.db)))
        journal = self.enterContext(closing(host.Journal(":memory:")))
        guest = Guest()
        tree = host.HostTree.open(self.store, journal, lambda step: guest, pach, quota,
                                  lambda *args: nullcontext())
        verdict = "HOLD" if quota == 400 else "PASS"
        for request in (call("spawn_agent", name="Capacity", task="Review quota"),
                        call("complete", result=verdict), call("inspect_agent", id="a2"),
                        call("pfs_put", path="/report.md", content=verdict + ". Withheld report"),
                        call("pps_run", pipeline="review-notes", commit="c1"),
                        call("pps_inspect", job="j1"), call("pfs_get", commit="c2"),
                        call("complete", result=verdict)):
            tree.step(dict(request, step_id=tree.prompt()["step_id"]))
        self.run = tree.run_id
        self.feed = ReviewFeed(self.db, self.policy, self.reviewer, pilot_project=PROJECT, host_step=True)

    def test_export_paged_hold_and_recheck_grants(self):
        self.build(400)
        out = StringIO()
        with redirect_stdout(out):
            console.main(["--runtime", str(self.root), "--project", PROJECT, "--name", "reviewer",
                          "--host-step", "--export", "--after", "6"])
        self.assertEqual(json.loads(out.getvalue()), dict(
            agents=2, files=2, jobs=1, events=2, project=PROJECT, version=8, console="observer-8.html"))
        self.assertEqual(self.checked, list(REPOS) * 2)
        page = (self.case / "observer-8.html").read_text()
        for text in ("Host-selected proposals", "HOLD", "vm-1", "vm-8"):
            self.assertIn(text, page)
        for text in ("Scripted model", "Withheld report", TOKEN, USER, host.IMAGE):
            self.assertNotIn(text, page)
        self.readable = "tasks"
        with self.assertRaises(PermissionError):
            self.feed.read(self.run, TOKEN, after=8)

    def test_pass_requires_explicit_opt_in_and_exact_scope(self):
        self.build(600)
        view = self.feed.read(self.run, TOKEN, after=7)
        self.assertEqual(view["agents"][0]["result"], "PASS")
        self.assertEqual([r["seq"] for r in view["sandbox_receipts"]], [8])
        with self.assertRaises(PermissionError):
            console.inspect(self.root, PROJECT, "reviewer")
        with self.assertRaises(ValueError):
            ReviewFeed(self.db, self.policy, self.reviewer, host_step=True)
        for change in (dict(project="pam-tree-1111111111"), dict(tenant="peer"), dict(role="worker")):
            self.grant(**change)
            with self.assertRaises(PermissionError):
                self.feed.read(self.run, TOKEN)

    def test_no_profile_substitution_or_incomplete_tree(self):
        self.build(400)
        spec = json.loads(self.store._db.execute("SELECT spec FROM runs").fetchone()[0])
        profile = spec["profile"]
        for other in ({"pilot": PROJECT}, {}, profile | {"host_step": True}, profile | {"host_step": 1.0},
                      profile | {"project": "pam-tree-0000000000"}, profile | {"extra": 1},
                      profile | {"image": "wrong"}, profile | {"transform": "wrong"}):
            with self.store._db as db:
                db.execute("UPDATE runs SET spec=?", (json.dumps(spec | {"profile": other}),))
            with self.assertRaises(PermissionError):
                self.feed.read(self.run, TOKEN)
        self.assertFalse(self.checked)
        _, state = self.store.load(self.run)
        for change in (dict(mode="simulation"), dict(project="foreign"), dict(jobs=[]),
                       dict(agents=state["agents"][:1]), dict(artifacts=state["artifacts"][:1])):
            with self.store._db as db:
                db.execute("UPDATE runs SET spec=?, state=?", (json.dumps(spec), json.dumps(state | change)))
            with self.assertRaises(PermissionError):
                self.feed.read(self.run, TOKEN)

    def test_exact_repository_inventory_and_no_file_grants(self):
        def authorize():
            self.reviewer(TOKEN, role="observer", tenant="synthetic", project=PROJECT)

        for repos in (REPOS[:-1], REPOS + ("extra",), REPOS + ("tasks",), ()):
            self.repos = repos
            with self.assertRaisesRegex(Blocked, "repo_mismatch"):
                authorize()
        self.repos = REPOS
        for repo in REPOS:
            self.readable = repo
            with self.assertRaisesRegex(Blocked, "scope_mismatch"):
                authorize()
        self.checked.clear()
        self.readable = None
        review._grants("cli", TOKEN, PROJECT, own=True)
        self.assertEqual(self.checked, [*REPOS, "evidence-a4", "evidence-a6"])
