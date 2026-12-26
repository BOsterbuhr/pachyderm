"""Offline, read-only Console for public simulation and live pilot snapshots."""
import base64
import hashlib
from html import escape
import json


# Never embed the entire runtime state. The snapshot producer must also keep
# sensitive data out of public text, including artifact contents.
_FIELDS = {
    "agents": ("id", "parent_id", "name", "task", "status", "result", "depth"),
    "events": ("seq", "agent_id", "kind", "summary", "detail", "tool"),
    "artifacts": ("id", "agent_id", "path", "content", "digest"),
    "jobs": ("id", "agent_id", "pipeline", "input_commit", "output_commit", "status"),
}
_PILOT_FIELDS = {
    "agents": ("sandbox_id", "sandbox_deleted"),
    "artifacts": ("project", "repo", "commit"),
    "jobs": ("project", "spec_commit", "pipeline_version", "source_commit", "sha256"),
}


def _field(row, key):
    value = row.get(key)
    if value is None:
        return None
    if key == "sandbox_deleted":
        if type(value) is not bool:
            raise ValueError("Expected a boolean for sandbox_deleted")
    elif key == "pipeline_version":
        if type(value) is not int or value < 1:
            raise ValueError("Expected a positive integer for pipeline_version")
    elif type(value) not in (str, int):
        raise ValueError(f"Expected public text or an integer for {key}")
    return value


def _hash(text):
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


def _attach_sandboxes(events, receipts):
    """Project only unambiguous per-turn receipts onto the public event copies."""
    by_turn = {}
    for receipt in receipts:
        seq, owner = receipt.get("seq"), receipt.get("agent_id")
        if type(seq) is not int or seq < 1 or not isinstance(owner, str) or not owner.strip():
            continue
        key = seq, owner
        # A duplicate cannot safely establish which sandbox executed the turn.
        by_turn[key] = None if key in by_turn else receipt
    for event in events:
        row = by_turn.get((event["seq"], event["agent_id"])) or {}
        ident, deleted = row.get("sandbox_id"), row.get("deleted")
        event["sandbox_id"] = ident if isinstance(ident, str) and ident.strip() else None
        event["sandbox_deleted"] = deleted if type(deleted) is bool else None


def render(snapshot: dict, *, observer=False) -> str:
    """Render public records. The host authorizes observer exports before rendering."""
    public = {key: _field(snapshot, key) for key in ("run_id", "goal", "mode")}
    pilot = public["mode"] == "live-pilot"
    banner = ""
    if pilot:
        public["project"] = _field(snapshot, "project")
        project = escape(str(public["project"] or "").strip() or "Unknown")
        label = "Live pilot"
        caption = "Recorded receipts · No independent verification in this viewer"
        banner = f"""<section class="pilot" aria-label="Pilot scope">
          <strong>Scripted model · real Pachyderm and OpenShell</strong>
          <span>Project <code>{project}</code></span>
          <p>These receipts describe the pilot run. They do not establish a change to the deployment target.</p>
        </section>"""
    elif public["mode"] == "simulation":
        label, caption = "Local simulation", "Simulated PFS and PPS records"
    else:
        label, caption = "Unknown mode", "Record origin unknown"
    for table, fields in _FIELDS.items():
        if pilot:
            fields += _PILOT_FIELDS.get(table, ())
        public[table] = [
            {key: _field(row, key) for key in fields}
            for row in snapshot.get(table, [])
        ]
    if pilot:
        _attach_sandboxes(public["events"], snapshot.get("sandbox_receipts") or [])
    if observer:
        for key in ("tenant", "project", "version"):
            public[key] = _field(snapshot, key)
        for artifact in public["artifacts"]:
            artifact.pop("content", None)
        banner += f"""<section class="observer" aria-label="Observer scope">
          <div class="meta"><b>Tenant</b><code>{escape(str(public["tenant"]))}</code>
          <b>Project</b><code>{escape(str(public["project"]))}</code>
          <b>Version</b><code>{escape(str(public["version"]))}</code></div>
          File contents are withheld. This offline copy remains readable if access changes.
        </section>"""
    # An HTML parser recognizes </script> even inside inert JSON strings.
    data = json.dumps(public, separators=(",", ":")).replace("<", r"\u003c")
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';
  script-src 'sha256-{_hash(_SCRIPT)}'; style-src 'sha256-{_hash(_STYLE)}';
  base-uri 'none'; form-action 'none'">
<title>Pachyderm Console · Agent Manager</title>
<style>{_STYLE}</style></head>
<body>
<header><div class="wrap bar">
  <svg viewBox="0 0 38 36" width="36" height="36" fill="none" aria-hidden="true">
    <path d="M4 27V16a12 12 0 0 1 12-12h6a10 10 0 0 1 10 10v12a5 5 0 0 1-10 0v-2M4 19v11h7v-7h6v7"
      stroke="#68ead0" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>
    <path d="M21 10v6a5 5 0 0 1-10 0v-3" stroke="#68ead0" stroke-width="3" stroke-linecap="round"/>
    <circle cx="27" cy="15" r="1.6" fill="white"/>
  </svg>
  <strong>Pachyderm</strong><span class="product">Agent Manager</span>
  <span class="offline">Read-only offline snapshot</span><span class="mode">{label}</span>
</div></header>
<main class="wrap">
  <noscript>Enable JavaScript to explore this offline snapshot.</noscript>
  {banner}
  <div class="intro">
    <div><div class="meta"><b>Run</b><code id="run"></code></div><h1 id="goal"></h1></div>
    <div id="progress"></div>
  </div>
  <div class="layout">
    <aside class="card" aria-labelledby="treeHeading">
      <div class="heading"><h2 id="treeHeading">Agent tree</h2><span class="count" id="size"></span></div>
      <nav id="tree" aria-label="Filter the snapshot by agent"></nav>
    </aside>
    <section class="card" id="activity" aria-label="Agent activity">
      <div id="agent" hidden></div>
      <div id="views" role="group" aria-label="Select records"></div>
      <div class="tools">
        <span role="status" id="scope"></span>
        <label id="filter"><input id="decisions" type="checkbox"> Decisions only</label>
      </div>
      <div id="records"></div>
    </section>
  </div>
  <footer>Read-only offline snapshot · {caption} · No live cluster connection</footer>
</main>
<script type="application/json" id="snapshot">{data}</script>
<script>{_SCRIPT}</script>
</body></html>"""


_STYLE = """
:root {
  --ink:#122a3c; --muted:#53687b; --line:#dfe6ec; --accent:#086a61;
  --mono:ui-monospace,Menlo,Consolas,monospace;
}
* {box-sizing:border-box}
[hidden] {display:none!important}
body {
  margin:0; background:#f4f7fa; color:var(--ink);
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  overflow-wrap:anywhere;
}
button,input,summary,label {cursor:pointer}
button {font:inherit; color:inherit; border:0; background:none; padding:0; text-align:left; overflow-wrap:anywhere}
button:hover,summary:hover {background:#f3f7fa}
:focus-visible {outline:3px solid #307ac5; outline-offset:2px}
h1,h2,h3,p,ul {margin:0; padding:0}
ul {list-style:none}
code,.meta,.seq {font:12px/1.5 var(--mono)}
.wrap {width:min(1240px,93%); margin:auto}
header {background:#102a39; color:white}
.bar,.heading,.tools,.meta,.agent-title,.event-meta,.node,.file,.job,.mode,.pick {
  display:flex; align-items:center; gap:10px;
}
.bar {min-height:68px}
.bar strong {font-size:19px; letter-spacing:-.6px}
.product {font-size:15px; border-left:1px solid #48606f; padding-left:18px; margin-left:8px; color:#d4e1e9}
.offline {margin-left:auto; font-size:13px; color:#c6d7e2}
.mode {padding:4px 12px; border:1px solid #486270; border-radius:20px; color:#e1eff4; font-size:13px}
.mode:before {content:""; width:7px; height:7px; border-radius:50%; background:#ffc669}
.pilot {display:flex; align-items:baseline; flex-wrap:wrap; gap:5px 20px; margin-top:22px;
  padding:14px 18px; border-radius:8px; background:#e2f3f1; color:#105d55}
.pilot p {width:100%; font-size:13px}
.pilot+.intro {margin-top:20px}
.observer {margin:22px 0 -12px; font-size:13px; color:var(--muted)}
.observer .meta {color:var(--ink)}
.intro {display:flex; align-items:center; gap:40px; justify-content:space-between; margin:34px 0 28px}
.meta {color:var(--muted); flex-wrap:wrap; gap:6px 10px; margin-bottom:8px}
.meta b {font:700 11px system-ui,sans-serif; letter-spacing:.1em; text-transform:uppercase}
h1 {font-size:clamp(23px,2.1vw,31px); letter-spacing:-.035em; line-height:1.23; font-weight:650; max-width:42em}
#progress {min-width:214px; color:var(--muted); font-size:13px}
#progress strong {font-size:18px; color:var(--ink); margin-right:6px}
.meter {display:flex; gap:3px; margin-top:8px}
.meter i {flex:1; height:6px; border-radius:2px; background:var(--color)}
.layout {display:grid; grid-template-columns:minmax(335px,32%) minmax(0,1fr); align-items:start; gap:22px}
.card {background:white; border-radius:15px; border:1px solid var(--line); box-shadow:0 2px 5px #14253706}
.heading {padding:18px 22px; border-bottom:1px solid var(--line)}
h2 {font-size:17px; letter-spacing:-.025em}
.count {background:#eef2f6; color:#4c6071; font-size:12px; font-weight:600; border-radius:7px; padding:1px 7px}
#tree {padding:12px}
.node {width:100%; border-radius:9px; padding:11px 10px; gap:9px; position:relative; min-height:50px}
.node[aria-pressed=true] {background:#e6f6f2; color:#075c55; box-shadow:inset 0 0 0 1px #bce6da}
.node strong {display:block; font-size:14px; font-weight:600; line-height:1.3}
.node small {display:block; color:var(--muted); margin-top:2px; font-size:12px}
.node .state {margin-left:auto; font-size:12px; font-weight:550; flex-shrink:0}
.node .arrow {margin-left:auto}
#tree ul ul {margin-left:24px}
#tree ul ul ul {margin-left:31px}
#tree li {position:relative; padding-top:4px}
#tree ul ul>li:before,#tree ul ul>li:not(:last-child):after {
  content:""; position:absolute; top:-2px; left:0; width:15px;
  height:36px; border-bottom:1.5px solid #bccbd5; border-left:1.5px solid #bccbd5; border-bottom-left-radius:8px;
}
#tree ul ul>li:not(:last-child):after {height:100%; width:0; border-bottom:0; border-radius:0}
#tree ul ul>li .node {margin-left:7px; width:calc(100% - 7px)}
svg {display:block; flex:none}
.green {--color:#08755e; --bg:#e2f6ee}
.blue {--color:#265da9; --bg:#e8f1ff}
.violet {--color:#7043aa; --bg:#f0eafd}
.gold {--color:#92600b; --bg:#fff4db}
.red {--color:#ac3f40; --bg:#ffecec}
.gray {--color:#546579; --bg:#eef2f6}
.state {color:var(--color)}
.mark {color:var(--color); background:var(--bg); width:28px; height:28px; flex:none; display:grid; place-items:center; border-radius:50%}
#agent {padding:22px 25px 0}
.agent-title {flex-wrap:wrap}
.agent-title h2 {font-size:21px}
#agent p {margin:9px 0; white-space:pre-wrap}
#agent p b {color:var(--muted); font-size:12px; margin-right:10px}
#views {display:flex; gap:26px; padding:0 24px; border-bottom:1px solid var(--line)}
.pick {color:var(--muted); padding:20px 0 16px; gap:8px; font-weight:600; border-bottom:3px solid transparent}
.pick[aria-pressed=true] {border-color:var(--accent); color:var(--accent)}
.pick[aria-pressed=true] .count {background:#dff5ee; color:#0d6458}
.tools {justify-content:space-between; color:var(--muted); font-size:13px; padding:15px 24px; flex-wrap:wrap}
label {display:flex; align-items:center; gap:7px}
input {width:15px; height:15px; margin:0; accent-color:var(--accent)}
#records {padding:4px 24px 22px}
.event {display:grid; grid-template-columns:34px 30px minmax(0,1fr); gap:11px; position:relative; padding:4px 0 22px}
.event:last-child {padding-bottom:0}
.event:not(:last-child):before {content:""; position:absolute; top:35px; bottom:-1px; left:58px; width:1px; background:var(--line)}
.seq {color:#5d7284; margin-top:5px; text-align:right}
.event-meta {gap:7px; color:var(--muted); font-size:13px; flex-wrap:wrap; min-height:28px}
.kind {font-size:12px; font-weight:650; color:var(--color); background:var(--bg); padding:1px 7px; border-radius:5px}
h3 {font-size:15px; font-weight:600; margin-top:3px; line-height:1.4}
.event p {margin-top:4px; color:var(--muted); white-space:pre-wrap}
.event .finding {border-left:3px solid #98d7ca; padding-left:10px; margin-top:8px; color:var(--ink)}
.event details {margin:9px 0 0; font-size:13px}
.event summary {padding:7px 12px; color:var(--accent)}
.empty {padding:38px 0; color:var(--muted); text-align:center; border-top:1px solid var(--line)}
details,.job-row {border:1px solid var(--line); border-radius:9px; margin-bottom:9px}
summary,.job-row {padding:14px}
summary::marker {color:var(--accent)}
.file {display:inline-flex; max-width:90%; vertical-align:middle}
.file b,.job b {font-family:var(--mono); font-size:13px}
.job {flex-wrap:wrap}
.job .kind {margin-left:auto}
.info {margin-top:6px; font-size:13px; color:var(--muted)}
.facts {display:grid; grid-template-columns:minmax(96px,25%) 1fr; gap:6px 12px;
  border-top:1px solid var(--line); padding-top:12px; margin:12px 0 0; font-size:13px}
.facts dt {color:var(--muted)}
.facts dd {font:13px/1.5 var(--mono); margin:0; min-width:0}
.caution {color:#835009; font-size:13px; margin-top:8px}
details .facts,details .caution {margin:0 14px 12px}
details .info {padding:0 14px 10px}
pre {margin:0; background:#f5f8fa; border-radius:0 0 9px 9px; border-top:1px solid var(--line); padding:16px;
  max-height:24em; overflow:auto; white-space:pre-wrap; font:13px/1.6 var(--mono)}
footer {color:var(--muted); text-align:center; font-size:12px; margin:22px 0 26px}
@media(min-width:901px) {
  aside {position:sticky; top:18px}
  #tree {max-height:calc(100vh - 104px); overflow:auto}
}
@media(max-width:900px) {
  .offline {display:none}
  .mode {margin-left:auto}
  .layout {grid-template-columns:minmax(0,1fr); gap:16px}
  .intro {align-items:start; flex-direction:column; gap:14px; margin:24px 0 18px}
  .meter {margin-top:3px}
  #progress strong {font-size:15px}
  #tree {max-height:360px; overflow:auto}
}
@media(max-width:600px) {
  .bar {min-height:58px; gap:6px}
  .bar strong {font-size:16px}
  .product,.pick svg {display:none}
  .mode {font-size:12px; padding:4px 8px; gap:6px}
  #agent,#records,.tools,#views {padding-left:14px; padding-right:14px}
  #views {gap:8px; justify-content:space-between}
  .pick {font-size:12px; gap:4px}
  .pick .count {padding:1px 4px; font-size:11px}
  #tree {padding:8px}
  #tree ul ul {margin-left:20px}
  #tree ul ul ul {margin-left:27px}
  .node {padding:9px 6px; gap:7px}
  .event {grid-template-columns:26px 28px minmax(0,1fr); gap:6px}
  .event:not(:last-child):before {left:45px}
}
"""


_SCRIPT = """
"use strict";
const get = id => document.getElementById(id);
const data = JSON.parse(get("snapshot").textContent);
const pilot = data.mode === "live-pilot";
const agents = new Map(data.agents.map(a => [a.id, a]));
const root = data.agents.find(a => !a.parent_id);
const nameFor = record => agents.get(record.agent_id)?.name || record.agent_id || "Unknown agent";
const icons = {
  tree: "M9 3h6v6H9z M12 9v4 M5 16v-3h14v3 M2 16h6v5H2z M16 16h6v5h-6z",
  arrow: "m9 6 6 6-6 6",
  check: "m5 12 5 5L20 7",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 7v5l3 2",
  close: "m6 6 12 12 M6 18 18 6",
  file: "M5 2h9l5 5v15H5z M14 2v6h5 M9 12h6 M9 16h6",
  job: "M2 9h6v6H2z M16 3h6v6h-6z M16 15h6v6h-6z M8 12h4 M16 6h-4v12h4",
  log: "M7 5h14 M7 12h14 M7 19h14 M3 5h.2 M3 12h.2 M3 19h.2",
  decision: "M12 2 22 12 12 22 2 12z M9 12l2 2 4-4",
  spawn: "M5 4v12a4 4 0 0 0 4 4h10 M5 6h14 M16 3l3 3-3 3 M16 17l3 3-3 3"
};
const statusColors = new Map([
  ["completed","green"], ["success","green"], ["running","blue"], ["failed","red"],
  ["queued","gold"], ["cancelled","gray"], ["incomplete","gold"]
]);
const eventStyles = new Map([
  ["decision",["Decision","decision","violet"]], ["spawn",["Delegation","spawn","blue"]],
  ["pfs",["PFS","file","gold"]], ["pps",["PPS","job","blue"]],
  ["complete",["Completion","check","green"]], ["cancel",["Cancellation","close","gray"]]
]);
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}
function icon(name, size=17) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const path = document.createElementNS(ns, "path");
  const attrs = {width:size, height:size, viewBox:"0 0 24 24", fill:"none",
    stroke:"currentColor", "stroke-width":1.9, "stroke-linecap":"round",
    "stroke-linejoin":"round", "aria-hidden":"true"};
  for (const [key,value] of Object.entries(attrs)) svg.setAttribute(key,value);
  path.setAttribute("d",icons[name]);
  svg.append(path);
  return svg;
}
function mark(name,color) {
  const circle = el("span","mark " + color);
  circle.append(icon(name,16));
  return circle;
}
const title = word => word ? String(word).charAt(0).toUpperCase() + String(word).slice(1) : "Unknown";
const color = status => statusColors.get(status) ?? "gray";
const count = (n, noun) => n + " " + noun + (n === 1 ? "" : "s");
const inScope = row => !selected || row.agent_id === selected.id;
let selected = null;
let view = "events";

get("run").textContent = data.run_id || "Unknown";
get("goal").textContent = data.goal || "Agent run";
get("size").textContent = agents.size;
const completed = data.agents.filter(a => a.status === "completed").length;
const meter = el("div","meter");
for (const agent of data.agents) {
  const segment = el("i",color(agent.status));
  segment.title = agent.name + " · " + title(agent.status);
  meter.append(segment);
}
get("progress").append(el("strong","",completed + " / " + agents.size), "agents completed", meter);

const seen = new Set();
function buildTree(list, parent) {
  for (const agent of data.agents) {
    if ((agent.parent_id || null) !== parent || seen.has(agent.id)) continue;
    seen.add(agent.id);
    const item = el("li");
    const button = el("button","node");
    const glyph = agent.status === "completed" ? "check" :
      ["failed","cancelled"].includes(agent.status) ? "close" : "clock";
    const label = el("span");
    const n = data.events.filter(e => e.agent_id === agent.id).length;
    label.append(el("strong","",agent.name), el("small","",agent.id + " · " + count(n,"event")));
    button.append(mark(glyph,color(agent.status)), label,
      el("span","state " + color(agent.status),title(agent.status)));
    addScope(button,agent);
    item.append(button);
    const children = el("ul");
    buildTree(children,agent.id);
    if (children.childElementCount) item.append(children);
    list.append(item);
  }
}
function addScope(button,agent) {
  button.setAttribute("aria-pressed",String(!agent));
  button.addEventListener("click",() => {
    selected = agent;
    for (const b of get("tree").querySelectorAll("button")) b.setAttribute("aria-pressed",String(b === button));
    get("decisions").checked = false;
    refresh();
    const activity = get("activity");
    if (window.matchMedia("(max-width:900px)").matches || activity.getBoundingClientRect().top < 0)
      activity.scrollIntoView();
  });
}
const all = el("button","node");
all.append(mark("tree","green"),el("strong","","All agents"),el("span","arrow"));
all.lastChild.append(icon("arrow"));
addScope(all,null);
const tree = el("ul");
buildTree(tree,null);
get("tree").append(all,tree);

function facts(entry, rows, record) {
  const list = el("dl","facts");
  let missing = false;
  for (const [key,value] of rows) {
    const known = value != null && String(value).trim() !== "";
    if (!known) missing = true;
    list.append(el("dt","",key),el("dd",known ? "" : "caution",known ? value : "Unknown"));
  }
  entry.append(list);
  if (missing) entry.append(el("p","caution","Incomplete record. Some fields are unknown."));
  if (record && (!data.project || record.project !== data.project))
    entry.append(el("p","caution","Cannot match this receipt to the run project."));
}

const cleanup = deleted => deleted == null ? null : deleted ? "Deleted" : "Not deleted";
function showAgent() {
  const panel = get("agent");
  panel.replaceChildren();
  panel.hidden = !selected && !root?.result;
  if (panel.hidden) return;
  const heading = el("div","agent-title");
  if (selected) {
    heading.append(el("h2","",selected.name), el("code","",selected.id),
      el("span","kind " + color(selected.status),title(selected.status)));
    panel.append(heading);
    if (selected.parent_id) {
      const parent = el("p");
      parent.append(el("b","","Parent"),agents.get(selected.parent_id)?.name || "Unknown",
        " · ",el("code","",selected.parent_id));
      panel.append(parent);
    }
    const task = el("p");
    task.append(el("b","","Task"), selected.task || "No task recorded");
    panel.append(task);
  } else {
    heading.append(el("h2","",root.name + " result"));
    panel.append(heading);
  }
  const result = el("p");
  if (selected) result.append(el("b","","Result"));
  result.append((selected || root).result || "No result recorded");
  panel.append(result);
  if (pilot && selected) {
    facts(panel, [
      ["Final sandbox",selected.sandbox_id],
      ["Cleanup",cleanup(selected.sandbox_deleted)]
    ]);
  }
}
function showEvent(e) {
  const [kind, glyph, tone] = eventStyles.get(e.kind) ?? [e.kind,"log","gray"];
  const article = el("article","event");
  const body = el("div");
  const byline = el("div","event-meta");
  byline.append(el("span","kind " + tone,kind),el("b","",nameFor(e)));
  if (e.tool) byline.append(el("code","",e.tool));
  body.append(byline, el("h3","",e.summary));
  if (e.detail) body.append(el("p","",e.detail));
  const actor = agents.get(e.agent_id);
  if (e.kind === "complete" && !selected && actor !== root && actor?.result)
    body.append(el("p","finding",actor.result));
  if (pilot) {
    const turn = el("details");
    const state = cleanup(e.sandbox_deleted);
    const description = e.sandbox_id && state ? state : "Incomplete receipt";
    turn.append(el("summary","","OpenShell sandbox · " + description));
    facts(turn,[["Sandbox ID",e.sandbox_id],["Cleanup",state]]);
    body.append(turn);
  }
  article.append(el("span","seq","#" + e.seq),mark(glyph,tone),body);
  return article;
}
function showFile(file) {
  const entry = el("details");
  const summary = el("summary");
  const line = el("span","file");
  line.append(icon("file"),el("b","",file.path || "Unknown path"));
  const commit = pilot ? file.commit : file.id;
  summary.append(line,el("div","info",nameFor(file) + " · Commit " + (commit || "Unknown")));
  entry.append(summary);
  if (pilot) {
    facts(entry,[["Project",file.project],["Repository",file.repo],["Commit",file.commit],
      ["Path",file.path],["Agent ID",file.agent_id],["SHA-256",file.digest]],file);
  } else {
    const hash = el("div","info");
    hash.append("SHA-256 ",el("code","",file.digest || "Unknown"));
    entry.append(hash);
  }
  const text = el("pre","",file.content ?? (data.tenant ? "File contents withheld" : "No content captured"));
  text.tabIndex = 0;
  entry.append(text);
  return entry;
}
function showJob(job) {
  const entry = el("article","job-row");
  const line = el("div","job");
  line.append(icon("job"), el("b","",job.pipeline || "Unknown pipeline"), el("code","",job.id || "Unknown job"),
    el("span","kind " + color(job.status),title(job.status)));
  entry.append(line,el("p","info",nameFor(job)));
  if (pilot) {
    facts(entry,[["Project",job.project],["Agent ID",job.agent_id],
      ["Pipeline version",job.pipeline_version],["Spec commit",job.spec_commit],
      ["Source commit",job.source_commit],["Input commit",job.input_commit],
      ["Output commit",job.output_commit],["Output SHA-256",job.sha256]],job);
    return entry;
  }
  const commits = el("p","info");
  commits.append("Input commit ",el("code","",job.input_commit)," → Output commit ",
    el("code","",job.output_commit));
  entry.append(commits);
  return entry;
}

const views = {
  events: ["Decision log","log","event",showEvent],
  artifacts: ["PFS files","file","file",showFile],
  jobs: ["PPS jobs","job","job",showJob]
};
const buttons = {};
for (const [key,[label,glyph]] of Object.entries(views)) {
  const button = el("button","pick");
  button.append(icon(glyph),label,el("span","count"));
  button.addEventListener("click",() => { view = key; refresh(); });
  get("views").append(button);
  buttons[key] = button;
}
function refresh() {
  showAgent();
  for (const [key,button] of Object.entries(buttons)) {
    button.setAttribute("aria-pressed",String(view === key));
    button.lastChild.textContent = data[key].filter(inScope).length;
  }
  get("filter").hidden = view !== "events";
  const only = view === "events" && get("decisions").checked;
  const rows = data[view].filter(row => inScope(row) && (!only || row.kind === "decision"));
  const [,,noun,draw] = views[view];
  const label = only ? "decision" : noun;
  get("scope").textContent = (selected?.name || "All agents") + " · " + count(rows.length,label);
  get("records").replaceChildren(...rows.map(draw));
  if (!rows.length) get("records").append(el("p","empty","No " + label + "s recorded for this selection."));
}
get("decisions").addEventListener("change",refresh);
refresh();
"""
