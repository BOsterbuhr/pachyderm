"""Real loopback mTLS, published host review data and simulated local native sessions."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
import json
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from pach_harness import console, local_login, native_review, pach_auth, view_service as service
from pach_harness.dispatch_demo import certificates
from pach_harness.pilot import IMAGE, TRANSFORM
from pach_harness.store import Store


EVIDENCE = Path(__file__).resolve().parents[2] / "evidence"
TREE = json.loads((EVIDENCE / "host-hold.json").read_bytes())
PROJECT = TREE["project"]
TOKENS = {"reviewer": "1" * 32, "peer": "2" * 32}


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required for ephemeral certificates")
class ViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.tls = Path(temp.name).resolve()
        roles = {name: ("synthetic", PROJECT, "observer") for name in ("reviewer", "peer", "unlisted")}
        roles.update(manager=("synthetic", PROJECT, "manager"),
                     other=("synthetic", "pam-tree-0000000000", "observer"))
        cls.pins = certificates(cls.tls, PROJECT, principals=roles)

    def private(self, path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.case, self.native = root / PROJECT, root / "native"
        for folder in (self.native, self.case):
            folder.mkdir(mode=0o700)
        self.policy = root / "identity.json"
        self.principals = [dict(sha256=self.pins[name], role="observer", tenant="synthetic", project=PROJECT)
                           for name in TOKENS]
        self.private(self.policy, dict(schema=1, principals=self.principals))
        self.review = self.native / f"{PROJECT}-review.json"
        user = "user:reviewer@pam.local"
        self.observer = dict(subject=user, principal=user, role="observer", project=PROJECT, tenant="synthetic")
        self.private(self.review, dict(schema=1, principals=[self.observer], revoked=[]))
        self.pin = dict(deployment_id="d" * 32, id="pilot", namespace=local_login.SCOPE)
        self.private(self.native / "cluster.json", self.pin)
        for name, token in TOKENS.items():
            local_login._write(self.native / f"{name}-session.json",
                               local_login._config(self.pin["deployment_id"], token))

        profile = dict(host_step=1, project=PROJECT, image=IMAGE, transform=TRANSFORM)
        state = {k: v for k, v in TREE.items() if k not in ("run_id", "events")}
        with closing(Store(self.case / "tree.db")) as store:
            # The recorded PPS packet is bound to the original public run identifier.
            with patch("pach_harness.store.uuid4", return_value=TREE["run_id"]):
                run = store.create("case", dict(profile=profile), state)
            for i, event in enumerate(TREE["events"]):
                store.commit(run, i, state, {k: v for k, v in event.items() if k not in ("seq", "at")})
        self.enterContext(patch.object(local_login, "PilotCluster"))
        self.enterContext(patch.object(pach_auth, "_read", self.read))
        self.enterContext(patch.object(native_review, "_read", self.read))
        self.grants = self.enterContext(patch.object(native_review, "_grants"))
        self.options = dict(port=0, runtime=root, tls_dir=self.tls / "service", host_step=True,
                            identity_policy=self.policy, reviewer_cert=self.tls / "reviewer/tls.crt",
                            peer_cert=self.tls / "peer/tls.crt")

    def read(self, cli, *args, token=None):
        if args == ("inspect", "cluster", "--raw"):
            return json.dumps(self.pin)
        self.assertEqual(args, ("auth", "whoami"))
        if token is None:
            return
        name, = (k for k, v in TOKENS.items() if v == token)
        expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        return f'You are "user:{name}@pam.local"\nsession expires: {expiry:%d %b %y %H:%M UTC}\n'

    def start(self):
        self.server = self.enterContext(service.ViewServer(**self.options))
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def request(self, path="/", *, name="reviewer", method="GET", headers=None, status=200):
        context = ssl.create_default_context(cafile=self.tls / "ca.crt")
        if name:
            context.load_cert_chain(self.tls / name / "tls.crt", self.tls / name / "tls.key")
        with closing(HTTPSConnection(*self.server.server_address, context=context, timeout=5)) as conn:
            conn.request(method, path, headers=headers or {})
            with conn.getresponse() as result:
                body = result.read()
                self.assertEqual(result.status, status)
                self.assertIn("no-store", result.getheader("Cache-Control"))
                self.assertEqual(result.getheader("X-Frame-Options"), "DENY")
                self.assertEqual(result.getheader("Referrer-Policy"), "no-referrer")
                self.assertIsNone(result.getheader("Access-Control-Allow-Origin"))
                self.assertIsNone(result.getheader("Set-Cookie"))
        if status == 403:
            self.assertEqual(body, b'{"error":"review unavailable"}')
        for private in (*TOKENS.values(), *self.pins.values(), "@pam.local", "session_token"):
            self.assertNotIn(private.encode(), body)
        return body

    def test_console_proxy_needs_both_identities_and_never_uses_named_sessions(self):
        self.private(self.policy, dict(schema=1, principals=self.principals[:1]))
        self.options.update(console_proxy=True, peer_cert=None)
        self.start()
        headers = {"authn-token": TOKENS["reviewer"]}
        with patch.object(local_login, "_session", side_effect=AssertionError) as profile:
            self.request("/", headers=headers, status=403)
            self.request("/events", status=403)
            self.request("/snapshot", status=403)
            self.request("/snapshot", headers={"authn-token": TOKENS["peer"]}, status=403)
            self.request("/snapshot", name="peer", headers=headers, status=403)
            self.request("/snapshot", headers=dict(headers, Cookie="forbidden"), status=403)
            data = json.loads(self.request("/snapshot", headers=headers))
            self.assertEqual(set(data), {"project", "run_id", "version", "target_effect",
                                        "agents", "events", "jobs", "artifacts"})
            self.assertEqual(data["project"], PROJECT)
            self.assertEqual(data["version"], len(TREE["events"]))
            self.assertEqual(data["target_effect"], "unknown")
            for key, field in (("jobs", "image"), ("artifacts", "content"), ("agents", "sandbox_id")):
                self.assertTrue(data[key] and all(field not in row for row in data[key]))
            self.grants.side_effect = PermissionError
            self.request("/snapshot", headers=headers, status=403)
            profile.assert_not_called()

    def test_html_feed_resume_and_native_revocation(self):
        self.start()
        page = self.request().decode()
        self.assertIn("Host-selected proposals", page)
        self.assertIn("connect-src 'self'", page)
        script = page.split("<script>")[1].split("</script>")[0]
        self.assertIn("script-src 'sha256-" + console._hash(script) + "'", page)
        style = page.split("<style>")[1].split("</style>")[0]
        self.assertIn("style-src 'sha256-" + console._hash(style) + "'", page)
        self.assertIn("Search events", script)
        self.assertIn('fetch("/events?after="', script)
        self.assertIn("document.documentElement.replaceChildren", script)
        if shutil.which("node"):
            subprocess.run(["node", "--check"], input=script.encode(), check=True, timeout=5)
        snapshot = json.loads(page.split('id="snapshot">')[1].split("</script>")[0])
        self.assertTrue(all("content" not in f for f in snapshot["artifacts"]))
        self.assertFalse(list(self.case.glob("*.html")))
        changes = json.loads(self.request("/events?after=4"))
        self.assertEqual([r["seq"] for r in changes["events"]], [5, 6, 7, 8])
        self.assertEqual(set(changes), {"run_id", "version", "next", "after", "events", "target_effect"})
        self.assertEqual(changes["run_id"], snapshot["run_id"])
        self.assertEqual(changes["target_effect"], "unknown")
        self.assertEqual(changes["next"], 8)
        self.assertEqual(json.loads(self.request("/events?after=8"))["events"], [])
        self.assertEqual(self.grants.call_count, 3)
        self.grants.side_effect = PermissionError("private native grant failure")
        self.request("/events?after=8", status=403)
        self.request(headers={"If-None-Match": "*"}, status=403)
        self.assertEqual(self.grants.call_count, 5)

    def test_certificate_and_observer_policy_revocation(self):
        self.start()
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            self.request(name=None)
        self.request(name="unlisted", status=403)
        self.request(name="peer", status=403)
        self.grants.assert_not_called()
        self.request()
        self.private(self.review, dict(schema=1, principals=[self.observer], revoked=[self.observer["subject"]]))
        self.request("/events?after=8", status=403)
        self.private(self.review, dict(schema=1, principals=[self.observer], revoked=[]))
        self.request()
        self.private(self.policy, dict(schema=1, principals=[]))
        self.request("/events?after=8", status=403)
        self.assertEqual(self.grants.call_count, 2)

    def test_scoped_search_reauthorizes_and_scans_only_public_events(self):
        self.start()
        for query, expected in (("q=CaPaCiTy", [1, 2, 3, 5]), ("after=4&q=capacity", [5]),
                                ("q=COORDINATOR&after=5", [6, 7, 8]), ("q=pps_run", [5]),
                                ("q=CPU+request", [2]), ("q=100m", []), ("q=" + PROJECT, []),
                                ("q=.%2A", [])):
            with self.subTest(query=query):
                result = json.loads(self.request("/events?" + query))
                self.assertEqual(result["next"], 8)
                self.assertEqual([row["seq"] for row in result["events"]], expected)
        self.request("/events?q=capacity", name="peer", status=403)
        self.assertEqual(self.grants.call_count, 8)
        self.grants.side_effect = PermissionError
        self.request("/events?q=CaPaCiTy", status=403)
        self.assertEqual(self.grants.call_count, 9)

    def test_search_rejects_control_characters_duplicate_fields_and_scope_changes(self):
        self.start()
        for query in ("q=", "q=+", "q=%00", "q=%ff", "q=%XX", "q=abc&q=def", "q=" + "a" * 81,
                      "q=abc&project=" + PROJECT, "q=abc&name=reviewer", "q=abc&tenant=synthetic"):
            with self.subTest(query=query):
                self.request("/events?" + query, status=403)
        self.grants.assert_not_called()

    def test_cert_uri_role_and_project_must_match(self):
        for name in ("manager", "other"):
            with self.subTest(name=name):
                self.principals[0]["sha256"] = self.pins[name]
                self.private(self.policy, dict(schema=1, principals=self.principals))
                self.options["reviewer_cert"] = self.tls / name / "tls.crt"
                self.start()
                self.request(name=name, status=403)
                self.grants.assert_not_called()

    def test_no_scope_input_no_writes_or_cross_origin_access(self):
        self.start()
        for path in ("/?project=" + PROJECT, "/events?name=peer", "/events?after=4&after=5",
                     "/events?after=-1", "/events?after=01", "/events?tenant=other", "/export",
                     "/files/abc", "/v1/claim", "//events", "/events?after=9"):
            with self.subTest(path=path):
                self.request(path, status=403)
        self.assertEqual(self.grants.call_count, 1)  # Future cursor checked after access.
        for method in ("POST", "DELETE", "PUT", "PATCH", "OPTIONS", "TRACE"):
            self.request(method=method, status=403)
        for headers in ({"Host": "other"}, {"Origin": "https://other"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Authorization": "Bearer other"}, {"Content-Length": "0"}):
            self.request(headers=headers, status=403)
        self.assertEqual(self.grants.call_count, 1)

    def test_reject_ambiguous_or_insecure_configuration(self):
        self.policy.chmod(0o644)
        with self.assertRaises(pach_auth.Blocked):
            service.ViewServer(**self.options)
        self.policy.chmod(0o600)
        with self.assertRaises(ValueError):
            service.ViewServer(**dict(self.options, peer_cert=self.options["reviewer_cert"]))
        with self.assertRaises(ValueError):
            service.ViewServer(**dict(self.options, peer_cert=None))


class BrowserTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node needed to exercise the event filter")
    def test_search_widget_restricts_the_decision_log_and_clears(self):
        setup = """
const assert = require("assert");
const data = {events:[{agent_id:"a1",summary:"public",secret:"private"},
                      {agent_id:"a2",tool:"complete"}]};
let changes = 0;
const refresh = () => changes++;
const nameFor = row => row.agent_id === "a2" ? "Capacity" : "Coordinator";
const el = (tag, cls, text) => ({text, append(){}, setAttribute(){}, focus(){this.focused=true;},
  addEventListener(key, fn){this[key]=fn;}});
const empty = {...el(), replaceChildren(...nodes){this.nodes=nodes;}};
let view = "events";
const nodes = {
  views: {...el(), after(){}}, tree: el(), decisions: el(),
  records: {querySelector: () => data.events.length ? null : empty}
};
const get = key => nodes[key];
"""
        check = """
query.value = "caPacIty"; query.input();
assert.deepStrictEqual(data.events.map(e=>e.agent_id), ["a2"]);
query.value = "private"; query.input();
assert.strictEqual(data.events.length, 0);
nodes.decisions.checked = true;
assert.strictEqual(empty.nodes[0] + empty.nodes[1].text, "No matches. Clear filters.");
view = "jobs"; nodes.views.click(); assert(search.hidden);
view = "events"; nodes.views.click(); assert(!search.hidden);
empty.nodes[1].click();
assert.strictEqual(query.value, "");
assert(query.focused && !nodes.decisions.checked);
assert.strictEqual(data.events.length, 2);
assert.strictEqual(changes, 3);
"""
        subprocess.run(["node"], input=(setup + service._SEARCH + check).encode(), check=True, timeout=5)

    @unittest.skipUnless(shutil.which("node"), "Node needed to exercise the browser poll callback")
    def test_rejected_poll_clears_the_dom(self):
        setup = """
const assert = require("assert");
const window = {addEventListener(){}};
let poll;
const setTimeout = fn => { poll = fn; };
const clearTimeout = () => {};
const document = {
  body: {textContent:"private"},
  documentElement:{replaceChildren(body){document.body = body;}},
  createElement: () => ({}),
  getElementById: () => ({textContent:'{"version":8,"run_id":"run"}'}),
  addEventListener(){}
};
const fetch = async (path, opts) => {
  assert.strictEqual(path, "/events?after=8");
  assert.strictEqual(opts.cache, "no-store");
  return {ok:false};
};
"""
        check = """
poll().then(() => assert.strictEqual(document.body.textContent, "Review unavailable. Reload to check access."));
"""
        subprocess.run(["node"], input=(setup + service._POLL + check).encode(), check=True, timeout=5)

    @unittest.skipUnless(shutil.which("node"), "Node needed to test delayed authorization responses")
    def test_rapid_tab_switches_cannot_restore_revoked_data(self):
        setup = """
const assert = require("assert");
const requests = [], timers = new Map();
const setTimeout = (fn, ms) => {timers.set(fn, ms); return fn;};
const clearTimeout = fn => timers.delete(fn);
const window = {addEventListener(name, fn){this[name]=fn;}};
const document = {
  hidden:false, body:{textContent:"private"},
  documentElement:{replaceChildren(body){document.body = body;}},
  createElement: () => ({}),
  getElementById: () => ({textContent:'{"version":8,"run_id":"run"}'}),
  addEventListener(name, fn){this[name]=fn;}
};
const fetch = (path, opts) => new Promise(resolve => requests.push({resolve, signal:opts.signal}));
const update = {run_id:"run",version:8,after:8,next:8,events:[],target_effect:"unknown"};
function visible(show){
  document.hidden = !show;
  document.visibilitychange();
}
const settle = () => new Promise(resolve=>setImmediate(resolve));
"""
        check = """
(async () => {
  const first = [...timers.keys()][0];
  first();
  let finish;
  requests[0].resolve({ok:true, json:()=>new Promise(resolve=>{finish=resolve;})});
  await settle();
  visible(false); visible(true);
  assert(requests[0].signal.aborted && document.body.hidden);
  finish(update);
  await settle();
  assert(document.body.hidden);
  visible(false); visible(true);
  assert(requests[1].signal.aborted);
  requests[2].resolve({ok:true,json:async()=>update});
  await settle();
  assert(!document.body.hidden);
  visible(false); visible(true);
  requests[3].resolve({ok:false});
  await settle();
  requests[1].resolve({ok:true,json:async()=>update});
  await settle();
  visible(false); visible(true); first();
  assert.strictEqual(requests.length,4);
  assert.strictEqual(timers.size,0);
  assert.strictEqual(document.body.textContent,"Review unavailable. Reload to check access.");
  assert(!document.body.hidden);
})().catch(e => {console.error(e);process.exitCode=1;});
"""
        subprocess.run(["node"], input=(setup + service._POLL + check).encode(), check=True, timeout=5)

    def test_page_size_and_projection(self):
        rows = [dict(seq=n, summary="ok", secret="private") for n in range(1, 50)]
        response = json.loads(service._events(dict(run_id="run", version=49, events=rows), 0))
        self.assertEqual(response["next"], 32)
        self.assertEqual(response["events"], [dict(seq=n, summary="ok") for n in range(1, 33)])
        view = dict(run_id="run", version=49, agents=[dict(id="a1", name="Coordinator")],
                    events=[dict(row, agent_id="a1") for row in rows])
        view["events"][-1]["summary"] = "needle"
        first = json.loads(service._events(view, 0, "needle"))
        self.assertEqual((first["next"], first["events"]), (32, []))
        view["events"] = view["events"][first["next"]:]
        last = json.loads(service._events(view, first["next"], "needle"))
        self.assertEqual((last["next"], last["events"][0]["seq"]), (49, 49))
