"""Tests for portable run snapshots. No browser or cluster needed."""
import base64
import hashlib
from html.parser import HTMLParser
import json
import unittest

from pach_harness.console import render
from pach_harness.store import Store
from pach_harness.tree import AgentTree
from pach_harness.tree_fixture import GOAL, TreeFixture


class Page(HTMLParser):
    """Parse the emitted HTML rather than trusting string delimiters in JSON."""

    def __init__(self, source):
        super().__init__()
        self.scripts = []
        self.tags = []
        self.style = self.policy = ""
        self.active = None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy":
            self.policy = attrs["content"]
        if tag == "script":
            self.scripts.append("")
        if tag in ("script", "style"):
            self.active = tag

    def handle_data(self, data):
        if self.active == "script":
            self.scripts[-1] += data
        if self.active == "style":
            self.style += data

    def handle_endtag(self, tag):
        if tag == self.active:
            self.active = None


class ConsoleTests(unittest.TestCase):
    def test_tree_snapshot(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        snapshot = AgentTree.create(store, GOAL, "test").run(TreeFixture())
        source = render(snapshot)
        public = json.loads(Page(source).scripts[0])
        self.assertEqual(public["goal"], GOAL)
        for table in ("agents", "artifacts", "jobs"):
            self.assertEqual(public[table], snapshot[table])
        self.assertEqual([e["seq"] for e in public["events"]],
                         [e["seq"] for e in snapshot["events"]])
        self.assertIn("Local simulation", source)
        self.assertIn("Read-only offline snapshot", source)
        self.assertEqual(source, render(snapshot))

    def test_pilot_public_receipts_and_cleanup(self):
        hidden = "private-test-state"
        job = dict(id="j1", pipeline="review", agent_id="a1", status="success",
                   project="demo", source_commit="source", input_commit="input",
                   output_commit="output", spec_commit="spec", pipeline_version=1,
                   sha256="a"*64)
        file = dict(id="f1", project="demo", repo="evidence", commit="source",
                    path="/report.md", content="public", digest="b"*64, agent_id="a1")
        snapshot = dict(mode="live-pilot", project="demo", endpoint=hidden,
                        agents=[dict(id="a1", sandbox_id="s1", sandbox_deleted=True,
                                     private_key=hidden, env=hidden),
                                dict(id="a2", sandbox_id="s2", sandbox_deleted=False),
                                dict(id="a3")],
                        artifacts=[dict(file, credentials=hidden)],
                        jobs=[dict(job, runtime=hidden)])
        source = render(snapshot)
        self.assertIn("Live pilot", source)
        self.assertIn("Scripted model · real Pachyderm and OpenShell", source)
        self.assertIn("do not establish a change to the deployment target", source)
        self.assertNotIn("Local simulation", source)
        self.assertNotIn("Simulated PFS", source)
        self.assertNotIn(hidden, source)
        public = json.loads(Page(source).scripts[0])
        self.assertEqual(public["project"], "demo")
        self.assertEqual(public["jobs"], [job])
        self.assertEqual(public["artifacts"], [file])
        self.assertEqual(public["agents"][0]["sandbox_id"], "s1")
        self.assertIs(public["agents"][0]["sandbox_deleted"], True)
        self.assertIs(public["agents"][1]["sandbox_deleted"], False)
        self.assertIsNone(public["agents"][2]["sandbox_deleted"])

    def test_live_turns_project_only_matching_public_sandbox_fields(self):
        attack = "</script><img src=x>"
        snapshot = {
            "mode": "live-pilot",
            "agents": [dict(id="a1", sandbox_id="final", sandbox_deleted=True)],
            "events": [dict(seq=1, agent_id="a1"), dict(seq=2, agent_id="a1")],
            "sandbox_receipts": [
                dict(seq=2, agent_id="a1", sandbox_id="final", deleted=True),
                dict(seq=1, agent_id="a1", sandbox_id=attack, deleted=False,
                     endpoint="private-test", result="private-test", image="private-test"),
            ],
        }
        source = render(snapshot)
        self.assertIn("Final sandbox", source)
        self.assertNotIn("private-test", source)
        page = Page(source)
        self.assertEqual(len(page.scripts), 2)
        self.assertNotIn("img", page.tags)
        public = json.loads(page.scripts[0])
        self.assertNotIn("sandbox_receipts", public)
        first, last = public["events"]
        self.assertEqual(first["sandbox_id"], attack)
        self.assertIs(first["sandbox_deleted"], False)
        self.assertEqual(last["sandbox_id"], "final")
        self.assertIs(last["sandbox_deleted"], True)
        self.assertNotIn("sandbox_id", snapshot["events"][0])
        simulation = render(dict(snapshot, mode="simulation"))
        self.assertNotIn("sandbox_id", json.loads(Page(simulation).scripts[0])["events"][0])

    def test_missing_ambiguous_or_unrelated_sandbox_is_unknown(self):
        receipt = dict(seq=1, agent_id="a1", sandbox_id="unrelated", deleted=True)
        snapshot = dict(mode="live-pilot", agents=[dict(id="a1", sandbox_id="final")],
                        events=[dict(seq=1, agent_id="a1", sandbox_id="unrelated")])
        for rows in ([], [dict(receipt, agent_id="a2")], [dict(receipt, seq=2)],
                     [dict(receipt, seq=True)], [receipt, receipt],
                     [dict(receipt, sandbox_id="", deleted="false")]):
            with self.subTest(rows=rows):
                source = render(dict(snapshot, sandbox_receipts=rows))
                self.assertNotIn("unrelated", source)
                event = json.loads(Page(source).scripts[0])["events"][0]
                self.assertIsNone(event["sandbox_id"])
                self.assertIsNone(event["sandbox_deleted"])

    def test_missing_pilot_evidence_keeps_unknowns(self):
        source = render(dict(mode="live-pilot", jobs=[dict(status="unknown")],
                             artifacts=[dict(id="local-file", project="other")]))
        self.assertIn("Project <code>Unknown</code>", source)
        public = json.loads(Page(source).scripts[0])
        self.assertIsNone(public["jobs"][0]["spec_commit"])
        self.assertIsNone(public["artifacts"][0]["commit"])
        self.assertEqual(public["artifacts"][0]["project"], "other")
        self.assertIn("Unknown mode", render({}))
        for row in ({"agents": [{"sandbox_deleted": "false"}]},
                    {"jobs": [{"pipeline_version": True}]}):
            with self.assertRaises(ValueError):
                render(dict(mode="live-pilot", **row))

    def test_pilot_project_is_text_and_extra_fields_are_pilot_only(self):
        attack = '</code><script>alert(1)</script><img src=x>'
        page = Page(render(dict(mode="live-pilot", project=attack)))
        self.assertEqual(len(page.scripts), 2)
        self.assertNotIn("img", page.tags)
        self.assertEqual(json.loads(page.scripts[0])["project"], attack)
        source = render(dict(mode="simulation", project="pilot-only",
                             agents=[dict(sandbox_id="pilot-only")],
                             jobs=[dict(spec_commit="pilot-only")]))
        self.assertNotIn("pilot-only", source)
        self.assertNotIn("Scripted model · real Pachyderm", source)

    def test_untrusted_content_cannot_break_out_of_data_script(self):
        attack = '</ScRiPt><script>alert(1)</script><img src=x onerror=alert(2)><!--\u2028& 🐘'
        snapshot = {"goal": attack, "run_id": attack, "agents": [{"name": attack}],
                    "events": [{"detail": attack}], "artifacts": [{"content": attack}],
                    "jobs": [{"pipeline": attack}]}
        page = Page(render(snapshot))
        self.assertEqual(len(page.scripts), 2)
        self.assertNotIn("img", page.tags)
        self.assertNotIn("<", page.scripts[0])
        public = json.loads(page.scripts[0])
        for key, value in snapshot.items():
            if isinstance(value, list):
                field = next(iter(value[0]))
                self.assertEqual(public[key][0][field], attack)
            else:
                self.assertEqual(public[key], attack)
        self.assertEqual(page.scripts[1], Page(render({})).scripts[1])
        self.assertNotIn("innerHTML", page.scripts[1])
        self.assertNotIn("insertAdjacentHTML", page.scripts[1])

    def test_drops_extra_state_and_rejects_structured_fields(self):
        hidden = "private-test-state"
        rendered = render({"history": hidden, "agents": [{"internal": hidden}],
                           "events": [{"summary": "OK", "args": hidden}]})
        self.assertNotIn(hidden, rendered)
        with self.assertRaises(ValueError):
            render({"events": [{"detail": {"private": hidden}}]})

    def test_offline_policy_matches_static_script_and_style(self):
        page = Page(render({}))
        self.assertIn("default-src 'none'", page.policy)
        self.assertIn("form-action 'none'", page.policy)
        self.assertNotIn("unsafe-inline", page.policy)
        for name, text in (("script", page.scripts[1]), ("style", page.style)):
            digest = base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
            self.assertIn(f"{name}-src 'sha256-{digest}'", page.policy)
        self.assertFalse(set(page.tags).intersection({"link", "a", "iframe", "form"}))
