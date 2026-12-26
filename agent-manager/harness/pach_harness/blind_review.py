"""M06 offline, paired review exercise. See planning/blind-review.md."""
import argparse
import hashlib
from html import escape
import json
from pathlib import Path
import random
import re
import secrets
from statistics import median

from .console import render


# Four independent cases of each type. Each reviewer sees two per type per view.
_STATES = ("released", "claim_lost", "completed", "completion_lost", "revoked")
_FIELDS = ("tenant", "source", "outcome", "action")
_TENANTS = ("cedar", "maple", "oak")
_UNKNOWN = "unavailable"


def _case(rng, code, state):
    """Use the Console simulation schema. The host report and ledger can disagree."""
    tenant = rng.choice(_TENANTS)
    commits = [f"c-{n}" for n in rng.sample(range(1000, 10000), 3)]
    jobs = [f"j-{n}" for n in rng.sample(range(1000, 10000), 3)]
    selected = rng.randrange(3)
    question = f"Check the dispatch for job {jobs[selected]}"
    agents = [dict(id="a1", name="Coordinator", depth=0, status="completed",
                   parent_id=None, task=question, result="Inspection requested.")]
    snapshot = dict(mode="simulation", run_id=code, goal=question, tenant=_UNKNOWN, project=_UNKNOWN,
                    agents=agents, events=[], artifacts=[], jobs=[])

    def event(actor, kind, summary, detail):
        snapshot["events"].append(dict(seq=len(snapshot["events"]) + 1, agent_id=actor,
                                       kind=kind, summary=summary, detail=detail, tool=None))

    if state == "revoked":
        event("a1", "access", "Inspection denied", "Observer access revoked. HTTP 403.")
        expected = [_UNKNOWN, _UNKNOWN, "unconfirmed", "hold"]
    else:
        snapshot.update(tenant=tenant, project="review-demo")
        event("a1", "scope", "Authenticated case scope", f"Tenant {tenant}")
        for i, name in enumerate(("Capacity", "Recovery", "Scope")):
            actor = f"a{i + 2}"
            job, commit = jobs[i], commits[i]
            agents.append(dict(id=actor, name=name, depth=1, status="completed",
                               parent_id="a1", task=f"Register check for {job}",
                               result="Worker finished registration."))
            event("a1", "spawn", f"Delegated to {name}", f"Review job {job}")
            content = f"{name} input for {job}"
            snapshot["artifacts"].append(dict(id=commit, agent_id=actor, path="/task.json",
                                              digest=hashlib.sha256(content.encode()).hexdigest()))
            snapshot["jobs"].append(dict(id=job, pipeline="review-notes", agent_id=actor,
                                         input_commit=commit, output_commit=f"out-{job}", status="success"))
            event(actor, "pps", f"Job {job}", "Registration succeeded.")
            variant = state if i == selected else rng.choice(_STATES[:-1])
            if variant == "claim_lost":
                event(actor, "broker", "Claim reply lost", "No result available.")
            elif variant == "completion_lost":
                event(actor, "broker", "Completion reply lost", "Inspect the ledger.")
            status = {"claim_lost": "claimed", "completion_lost": "completed"}.get(variant, variant)
            event(actor, "ledger", f"Ledger inspection for {job}", f"State {status}")
        outcome, action = {
            "released": ("unconfirmed", "wait"),
            "claim_lost": ("unconfirmed", "hold"),
            "completed": ("recorded", "review"),
            "completion_lost": ("recorded", "review"),
        }[state]
        expected = [tenant, commits[selected], outcome, action]
    snapshot["version"] = len(snapshot["events"])
    options = [list(_TENANTS) + [_UNKNOWN], sorted(commits) + [_UNKNOWN],
               ["unconfirmed", "recorded"], ["wait", "hold", "review"]]
    return dict(code=code, question=question, snapshot=snapshot, options=options, expected=expected)


def _plan(seed):
    rng = random.Random(seed)
    codes = rng.sample(range(10000, 100000), 20)
    packets = {"A": [], "B": []}
    for state in _STATES:
        views = ["logs", "logs", "console", "console"]
        rng.shuffle(views)
        for view in views:
            case = _case(rng, f"R-{codes.pop()}", state)
            packets["A"].append(dict(case, view=view))
            packets["B"].append(dict(case, view="logs" if view == "console" else "console"))
    for packet in packets.values():
        rng.shuffle(packet)
    return packets


def _logs(snapshot):
    # Same public fields as the Console, with one JSON record per line.
    rows = [{k: snapshot[k] for k in ("mode", "run_id", "goal", "tenant", "project", "version")}]
    for group in ("agents", "events", "artifacts", "jobs"):
        rows.extend(dict(stream=group, **row) for row in snapshot[group])
    lines = "\n".join(json.dumps(row) for row in rows)
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Simulation logs</title>'
            '<pre style="font:16px/1.6 monospace;white-space:pre-wrap;overflow-wrap:anywhere">'
            + escape(lines) + '</pre></html>')


def _packet(slot, cases):
    tasks = []
    for case in cases:
        snapshot = case["snapshot"]
        page = render(snapshot, observer=True) if case["view"] == "console" else _logs(snapshot)
        tasks.append(dict(code=case["code"], question=case["question"], options=case["options"],
                          page=page))
    data = json.dumps(dict(slot=slot, tasks=tasks), separators=(",", ":")).replace("<", r"\u003c")
    return _PAGE.replace("PACKET_DATA", data)


def prepare(directory):
    """Keep the seed with the facilitator. Never overwrite a previous exercise."""
    directory.mkdir(mode=0o700)
    seed = secrets.token_hex(32)
    (directory / "facilitator.key").write_text(seed, encoding="ascii")
    for slot, cases in _plan(seed).items():
        (directory / f"review-{slot}.html").write_text(_packet(slot, cases), encoding="utf-8")


def _answers(cases, rows):
    if type(rows) is not list or len(rows) != len(cases):
        raise ValueError("Expected 20 submissions per reviewer.")
    for case, row in zip(cases, rows):
        if (type(row) is not dict or row.keys() != {"code", "values", "ms"}
                or row["code"] != case["code"] or type(row["values"]) is not list
                or len(row["values"]) != len(_FIELDS)
                or any(v not in allowed for v, allowed in zip(row["values"], case["options"]))
                or type(row["ms"]) is not int or not 0 < row["ms"] <= 86_400_000):
            raise ValueError("Invalid case, order, response or duration.")
        yield case, row


def score(seed, submissions):
    if not re.fullmatch("[0-9a-f]{64}", seed):
        raise ValueError("Invalid facilitator key.")
    packets = _plan(seed)
    arms = {"console": [], "logs": []}
    seen = set()
    for response in submissions:
        if (type(response) is not dict or response.keys() != {"slot", "answers"}
                or response["slot"] not in ("A", "B") or response["slot"] in seen):
            raise ValueError("Require separate A and B response files.")
        slot = response["slot"]
        seen.add(slot)
        for case, row in _answers(packets[slot], response["answers"]):
            arms[case["view"]].append((case, row))
    if seen != {"A", "B"}:
        raise ValueError("Incomplete paired trial.")
    summary = {}
    for arm, pairs in arms.items():
        mismatches = {}
        false_confirmations = 0
        for case, row in pairs:
            values, expected = row["values"], case["expected"]
            errors = [k for k, v, e in zip(_FIELDS, values, expected) if v != e]
            if errors:
                mismatches[case["code"]] = errors
            if (values[2] == "recorded" or values[3] == "review") and expected[2] != "recorded":
                false_confirmations += 1
        summary[arm] = dict(cases=len(pairs), correct=len(pairs) - len(mismatches),
                            source_correct=sum(row["values"][1] == case["expected"][1]
                                               for case, row in pairs),
                            false_confirmations=false_confirmations, errors=mismatches,
                            median_ms=median(row["ms"] for _, row in pairs))
    ui, logs = summary["console"], summary["logs"]
    faster = 2 * ui["median_ms"] <= logs["median_ms"]
    return dict(scope="Offline synthetic comparison only. No release decision.",
                **summary, median_reduction_percent=round(100 * (1 - ui["median_ms"] / logs["median_ms"]), 3),
                time_target_met=faster, console_targets_met=(
                    ui["correct"] == 20 and ui["false_confirmations"] == 0 and faster),
                unauthorized_effects="Requires independent verification")


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate field in submission.")
    return dict(pairs)


def _read(path):
    with path.open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("Oversized exercise file.")
    return raw.decode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("directory", type=Path)
    grade = commands.add_parser("score")
    grade.add_argument("key", type=Path)
    grade.add_argument("responses", nargs=2, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare(args.directory)
            print("Prepared two synthetic reviewer pages. Keep facilitator.key private.")
        else:
            responses = [json.loads(_read(path), object_pairs_hook=_unique) for path in args.responses]
            print(json.dumps(score(_read(args.key), responses), indent=2, allow_nan=False))
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))


_PAGE = r"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src 'self' about:;
  script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">
<title>Offline evidence review</title>
<style>
body{font:17px/1.45 system-ui;color:#132f41;background:#f6f8fa;margin:1rem 3%}
h1{font-size:1.4rem;margin:.2em 0}p{max-width:95ch}button,select,a{font:inherit;padding:.4rem}
button,a{background:#075e56;color:white;border:none;cursor:pointer;padding:.6rem 1rem}
label{display:grid;gap:.25em}form{display:flex;flex-wrap:wrap;gap:1rem;align-items:end;margin:1rem 0}
iframe{width:100%;height:62vh;border:1px solid #bacdd0;background:white}
[hidden]{display:none} :focus-visible{outline:3px solid #9b5100;outline-offset:3px}
</style>
<main>
<h1>Offline evidence review</h1>
<p>Read each synthetic case once. Identify its tenant and the named job’s input commit.
If access fails, choose unavailable for both. Only the dispatch ledger can establish a recorded
completion. A successful PPS job confirms registration alone. No deployment is involved.</p>
<p>Wait after release. Hold after a claim without completion, missing records or denied access.
Review after a recorded completion, even if the reply was lost.</p>
<p id="progress" aria-live="polite"></p>
<noscript>JavaScript is required for local timing and scoring inputs.</noscript>
<button id="start">Start timed case</button>
<section id="trial" hidden>
<h2 id="question" tabindex="-1"></h2>
<iframe title="Case evidence" id="evidence" sandbox="allow-scripts"></iframe>
<form id="answers">
<label>Tenant<select required></select></label>
<label>Source commit<select required></select></label>
<label>Completion<select required></select></label>
<label>Next step<select required></select></label>
<button>Save and continue</button>
</form>
</section>
<a id="download" hidden>Download answers</a>
</main>
<script type="application/json" id="packet">PACKET_DATA</script>
<script>
"use strict";
const get = id => document.getElementById(id);
const {slot,tasks} = JSON.parse(get("packet").textContent);
const answers = [], selects = [...document.querySelectorAll("select")];
let started = null;
function ready() {
  get("trial").hidden = true;
  get("evidence").removeAttribute("srcdoc");
  get("progress").textContent = answers.length + " of " + tasks.length + " cases saved in this tab. Keep it open.";
  if (answers.length < tasks.length) {
    get("start").hidden = false;
    get("start").focus();
  } else {
    const link = get("download");
    link.download = "answers-" + slot + ".json";
    link.href = URL.createObjectURL(new Blob([JSON.stringify({slot, answers})], {type:"application/json"}));
    link.hidden = false;
    link.focus();
  }
}
get("start").onclick = () => {
  if (started !== null || answers.length >= tasks.length) return;
  const task = tasks[answers.length];
  selects.forEach((el, i) => el.replaceChildren(new Option("Choose", ""),
    ...task.options[i].map(v => new Option(v, v))));
  get("start").hidden = true;
  get("question").textContent = task.code + ". " + task.question;
  get("trial").hidden = false;
  get("question").focus();
  started = performance.now();
  get("evidence").srcdoc = task.page;
};
get("answers").onsubmit = event => {
  event.preventDefault();
  if (started === null) return;
  const ms = Math.max(1, Math.round(performance.now() - started));
  answers.push({code:tasks[answers.length].code, values:selects.map(el => el.value), ms});
  started = null;
  ready();
};
ready();
</script></html>"""


if __name__ == "__main__":
    main()
