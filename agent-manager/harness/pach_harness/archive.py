"""Sign and review a bounded, public synthetic tree outside the runtime."""
import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

_MAX_JSON = 1 << 20
_MAX_FILE = 16 << 10
_MAX_TOTAL = 64 << 10
_INVENTORY = {"manifest.json", "manifest.sig", "snapshot.json"}
_FIELDS = {
    "agents": "id parent_id name task depth status result",
    "events": "seq agent_id kind summary detail tool at",
    "artifacts": "id agent_id path content digest",
    "jobs": "id agent_id pipeline input_commit output_commit status",
}
_PILOT = {"artifacts": "project repo commit",
          "jobs": "project spec_commit pipeline_version source_commit sha256 image data_total data_processed"}
_EVENT_KINDS = {
    "spawn_agent": "spawn", "cancel_agent": "cancel", "list_agents": "decision",
    "inspect_agent": "decision", "wait_agent": "decision", "complete": "complete",
    "pfs_put": "pfs", "pfs_get": "pfs", "pps_run": "pps", "pps_inspect": "pps",
}
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bbearer\s+\S+|"
    r"""\b(?:api[-_]?key|password|private[-_]?key|access[-_]?token|secret|token)["']?\s*[:=]""",
    re.I,
)
_COMMIT = re.compile("[0-9a-f]{32}")
_DIGEST = re.compile("[0-9a-f]{64}")


class ArchiveError(ValueError):
    """Reject an invalid export without printing sensitive input or tool errors."""


def _require(test, message):
    if not test:
        raise ArchiveError(message)


def _read(path, limit):
    with open(path, "rb", opener=lambda name, flags: os.open(
            name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        info = os.fstat(f.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected regular file")
        data = f.read(limit + 1)
        _require(0 < len(data) <= limit, "Empty or oversized file")
        return data


def _write(path, data):
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        out.write(data)


def _json(data):
    def unique(pairs):
        obj = dict(pairs)
        _require(len(obj) == len(pairs), "Duplicate JSON field")
        return obj
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ArchiveError("Invalid snapshot JSON") from None


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def _text(value, limit=256, *, empty=False):
    _require(isinstance(value, str) and len(value) <= limit and (empty or value.strip())
             and not _SECRET.search(value), "Invalid, oversized or sensitive public field")
    return value


def _public(snapshot):
    """Keep credentials, raw arguments, private state and arbitrary nested data out."""
    _require(isinstance(snapshot, dict), "Expected a tree")
    mode = snapshot.get("mode")
    _require(mode in ("simulation", "pachyderm-pilot", "live-pilot"), "Unsupported tree mode")
    tree = dict(mode=mode, run_id=_text(snapshot.get("run_id")), goal=_text(snapshot.get("goal"), 4096))
    fields = _FIELDS.copy()
    if mode != "simulation":
        tree["project"] = _text(snapshot.get("project"))
        for table, extra in _PILOT.items():
            fields[table] += " " + extra
    if mode == "live-pilot":
        fields["agents"] += " sandbox_id sandbox_deleted"
        fields["sandbox_receipts"] = ("seq agent_id sandbox sandbox_id image policy_sha256 revision "
                                      "step_sha256 deleted gateway version driver workspace")
    for table, names in fields.items():
        rows = snapshot.get(table, [] if table == "sandbox_receipts" else None)
        limit = 10 if table == "agents" else 210
        _require(isinstance(rows, list) and len(rows) <= limit, "Missing or oversized table")
        tree[table] = []
        for row in rows:
            _require(isinstance(row, dict), "Expected a public record")
            projected = {}
            for field in names.split():
                if field not in row:
                    continue
                value = row[field]
                if value is not None:
                    if field in ("seq", "depth", "pipeline_version", "revision",
                                 "data_total", "data_processed"):
                        _require(type(value) is int, "Expected a number")
                    elif field in ("sandbox_deleted", "deleted"):
                        _require(type(value) is bool, "Expected a cleanup flag")
                    else:
                        _text(value, _MAX_FILE if field == "content" else 4096, empty=True)
                projected[field] = value
            tree[table].append(projected)
    return tree


def _check_agents(tree, gaps):
    agents = {}
    for i, agent in enumerate(tree["agents"], 1):
        aid, parent = agent.get("id"), agent.get("parent_id")
        _require(aid == f"a{i}", "Invalid or duplicate agent identity")
        _require((i == 1 and parent is None and agent.get("depth") == 0)
                 or (parent in agents and agent.get("depth") == agents[parent]["depth"] + 1 <= 3),
                 "Invalid parent or depth")
        if not all(agent.get(k) for k in ("name", "task", "result")) or agent.get("status") != "completed":
            gaps.append(f"{aid} has unfinished work or a missing result")
        agents[aid] = agent
    _require(agents, "Missing root")
    return agents


def _check_events(tree, agents, gaps):
    calls = Counter()
    finished = set()
    spawns = []
    previous, timestamp = 0, None
    for event in tree["events"]:
        seq, aid, tool = event.get("seq"), event.get("agent_id"), event.get("tool")
        _require(aid in agents, "Invalid event owner")
        _require(seq is not None and previous < seq <= 210, "Invalid event order")
        if seq != previous + 1:
            gaps.append(f"Missing events before {seq}")
        previous = seq
        if event.get("at"):
            try:
                at = datetime.fromisoformat(event["at"])
            except ValueError:
                raise ArchiveError("Invalid timestamp") from None
            _require(at.tzinfo is not None and (timestamp is None or timestamp <= at),
                     "Invalid timestamp order")
            timestamp = at
        else:
            gaps.append(f"Missing timestamp at {seq}")
        ancestor = aid
        while ancestor:
            _require(ancestor not in finished, "Event after an agent or ancestor finished")
            ancestor = agents[ancestor].get("parent_id")
        # AgentTree.fail records a host decision without a tool. A blocked
        # completion also records a decision when descendants are unresolved.
        status = agents[aid].get("status")
        kind = _EVENT_KINDS.get(tool)
        if (tool is None and status == "failed") or (tool == "complete" and status == "incomplete"):
            kind = "decision"
        _require(kind and event.get("kind") == kind, "Unknown tool or event kind")
        if tool == "pps_run":
            _require(calls[aid, "pfs_put"], "PPS run lacks a prior PFS write by its owner")
        if tool in ("complete", None):
            finished.add(aid)
        if tool == "spawn_agent":
            spawns.append((aid, seq))
        if not event.get("summary") or not event.get("detail"):
            gaps.append(f"Missing public decision at {seq}")
        calls[aid, tool] += 1
    if len(spawns) == len(agents) - 1:
        # Tree allocates a2, a3, ... in successful delegation order.
        start = {"a1": 0}
        for child, (parent, seq) in zip(tree["agents"][1:], spawns):
            _require(child["parent_id"] == parent, "Inconsistent delegation owner")
            start[child["id"]] = seq
        _require(all(start[e["agent_id"]] < e["seq"] for e in tree["events"]),
                 "Event precedes delegation")
    for aid in agents:
        children = sum(row.get("parent_id") == aid for row in agents.values())
        if calls[aid, "spawn_agent"] != children:
            gaps.append(f"{aid} has a delegation gap")
        if calls[aid, "complete"] != 1:
            gaps.append(f"{aid} lacks one final decision")
    return calls


def _consistent(rows, fields, label):
    # Missing values remain coverage gaps. A contradiction is invalid even
    # when some of the other receipt fields are missing.
    for field in fields:
        values = {row[field] for row in rows if row.get(field)}
        _require(len(values) <= 1, f"Inconsistent {label} {field}")


def _check_sandboxes(tree, agents, gaps):
    _consistent(tree["sandbox_receipts"],
                ("policy_sha256", "gateway", "driver", "image", "version", "workspace"), "sandbox")
    owners = {e["seq"]: e["agent_id"] for e in tree["events"]}
    last = {aid: seq for seq, aid in owners.items()}
    seen, previous = set(), 0
    for row in tree["sandbox_receipts"]:
        seq, aid, sandbox = row.get("seq"), row.get("agent_id"), row.get("sandbox_id")
        _require(seq is not None and previous < seq <= 210 and aid in agents,
                 "Invalid sandbox sequence or agent")
        previous = seq
        if seq not in owners:
            gaps.append(f"Missing sandbox event {seq}")
        else:
            _require(owners.pop(seq) == aid, "Sandbox owner mismatch")
        if not sandbox or row.get("deleted") is not True:
            gaps.append(f"Missing sandbox or deletion receipt at {seq}")
        if sandbox:
            _require(sandbox not in seen, "Reused sandbox")
            seen.add(sandbox)
            if last.get(aid) == seq and agents[aid].get("sandbox_id"):
                _require(agents[aid]["sandbox_id"] == sandbox, "Wrong final sandbox")
        if not (all(row.get(k) for k in ("image", "gateway", "driver", "version", "workspace", "sandbox"))
                and (row.get("revision") or 0) > 0
                and _DIGEST.fullmatch(row.get("step_sha256") or "")
                and _DIGEST.fullmatch(row.get("policy_sha256") or "")):
            gaps.append(f"Incomplete sandbox receipt at {seq}")
    for seq in owners:
        gaps.append(f"Missing sandbox receipt at {seq}")
    for aid, agent in agents.items():
        if not agent.get("sandbox_id") or agent.get("sandbox_deleted") is not True:
            gaps.append(f"{aid} lacks a sandbox or cleanup receipt")


def _check_receipts(tree, agents, calls, gaps):
    pilot = tree["mode"] != "simulation"
    if pilot:
        # This pilot permits exactly one project and one review-notes revision.
        _consistent(tree["jobs"], ("spec_commit", "image"), "PPS")
    files, jobs = {}, set()
    runs = {(e["seq"], e["agent_id"]) for e in tree["events"] if e.get("tool") == "pps_run"}
    total = 0
    for row in tree["artifacts"]:
        aid, ident = row.get("agent_id"), _text(row.get("id"))
        _require(aid in agents and ident not in files, "Invalid artifact owner or duplicate ID")
        content = _text(row.get("content"), _MAX_FILE).encode()
        total += len(content)
        _require(len(content) <= _MAX_FILE and total <= _MAX_TOTAL, "Artifact budget exceeded")
        _require(sha256(content).hexdigest() == row.get("digest"), "Artifact digest mismatch")
        _require(re.fullmatch(r"/[a-zA-Z0-9][a-zA-Z0-9._-]*(?:/[a-zA-Z0-9][a-zA-Z0-9._-]*)*",
                              _text(row.get("path"))), "Invalid artifact path")
        if pilot:
            _require(row.get("project") == tree["project"] and _COMMIT.fullmatch(ident)
                     and row.get("commit") == ident and (row.get("repo"), row["path"]) in
                     ((f"evidence-{aid}", "/report.md"), ("review-notes", "/task.json")),
                     "Invalid PFS receipt")
        files[ident] = row
    for job in tree["jobs"]:
        aid, jid = job.get("agent_id"), _text(job.get("id"))
        _require(aid in agents and jid not in jobs, "Invalid job owner or duplicate ID")
        jobs.add(jid)
        _require(job.get("pipeline") == "review-notes", "Unknown pipeline")
        if job.get("status") != "success":
            gaps.append(f"{aid} lacks a successful job receipt")
        source = files.get(job.get("source_commit" if pilot else "input_commit"))
        output = files.get(job.get("output_commit"))
        for item in (source, output):
            if item is None:
                gaps.append(f"{aid} lacks a referenced file")
            else:
                _require(item["agent_id"] == aid, "Job used another agent's file")
        if pilot:
            _require(job.get("project") == tree["project"], "Wrong job project")
            if not all(job.get(k) for k in _PILOT["jobs"].split() + ["input_commit", "output_commit"]):
                gaps.append(f"{aid} has an incomplete PPS receipt")
                continue
            _require(job["pipeline_version"] == 1 and job["data_total"] == job["data_processed"] == 1
                     and _DIGEST.fullmatch(job["sha256"])
                     and _COMMIT.fullmatch(job["spec_commit"])
                     and _COMMIT.fullmatch(job["source_commit"])
                     and _COMMIT.fullmatch(job["input_commit"])
                     and jid == job["input_commit"] == job["output_commit"], "Invalid PPS receipt")
        if source and output:
            content = source["content"]
            if pilot:
                _require(source["repo"] == f"evidence-{aid}" and output["repo"] == "review-notes"
                         and output["digest"] == job["sha256"], "Wrong source or PPS output")
                packet = _json(output["content"].encode())
                _require(isinstance(packet, dict) and type(packet.get("turn")) is int,
                         "Invalid task packet")
                turn = packet["turn"]
                expected = dict(schema=1, run_id=tree["run_id"], actor=aid, turn=turn,
                                source_commit=source["commit"], repo=source["repo"],
                                sha256=source["digest"], lines=len(content.splitlines()),
                                words=len(content.split()))
                _require(_encode(expected) == output["content"].encode(), "Task packet mismatch")
                if (turn, aid) not in runs:
                    gaps.append(f"{aid} has no matching PPS event")
                runs.discard((turn, aid))
            else:
                expected = (f'Input: {source["id"]}\nLines: {len(content.splitlines())}\n'
                            f'Words: {len(content.split())}\nSHA-256: {source["digest"]}\n')
                _require(output["path"] == f"/reviews/{jid}.txt" and output["content"] == expected,
                         "Wrong simulated PPS output")
    for aid in agents:
        count = calls[aid, "pps_run"]
        writes = calls[aid, "pfs_put"] + count
        if sum(j["agent_id"] == aid for j in tree["jobs"]) != count:
            gaps.append(f"{aid} has a PPS receipt gap")
        if sum(f["agent_id"] == aid for f in files.values()) != writes:
            gaps.append(f"{aid} has a PFS receipt gap")


def _review(tree):
    gaps = []
    agents = _check_agents(tree, gaps)
    calls = _check_events(tree, agents, gaps)
    _check_receipts(tree, agents, calls, gaps)
    if tree["mode"] == "live-pilot":
        _check_sandboxes(tree, agents, gaps)
    return dict(run_id=tree["run_id"], completeness="incomplete" if gaps else "complete",
                gaps=list(dict.fromkeys(gaps)), target_effect="unknown", snapshot=tree)


def _manifest(data):
    return _encode({"format": "pach-harness-tree/v1", "files": {
        "snapshot.json": {"bytes": len(data), "sha256": sha256(data).hexdigest()}}})


def _openssl(directory, key, manifest, *, signature=None):
    """The operator supplies the key independently. Never resolve a key from evidence."""
    executable = shutil.which("openssl")
    _require(executable, "OpenSSL is required")
    key = Path(key).resolve(strict=True)
    _require(not key.is_relative_to(directory.resolve()) and key.is_file()
             and key.stat().st_size <= 16384, "Expected a separate PEM key")
    with tempfile.TemporaryDirectory() as temp:
        if signature is None:
            args = ["-sign", str(key), "-passin", "pass:"]
        else:
            sig = Path(temp) / "manifest.sig"
            sig.write_bytes(signature)
            args = ["-verify", str(key), "-signature", str(sig)]
        result = subprocess.run([executable, "dgst", "-sha256", *args], input=manifest,
                                env={"HOME": temp, "OPENSSL_CONF": os.devnull}, cwd=temp,
                                capture_output=True, timeout=10)
        _require(result.returncode == 0, "Could not sign or verify manifest")
        return result.stdout


def export_archive(snapshot: dict, directory: Path, *, signing_key: Path) -> dict:
    """Sign a minimized public snapshot into a fresh private directory."""
    directory = Path(directory)
    public = _public(snapshot)
    report = _review(public)
    data = _encode(public)
    _require(len(data) <= _MAX_JSON, "Oversized public snapshot")
    manifest = _manifest(data)
    signature = _openssl(directory, signing_key, manifest)
    _require(0 < len(signature) <= 1024, "Invalid signature size")
    directory.mkdir(mode=0o700)
    for name, payload in (("snapshot.json", data), ("manifest.json", manifest),
                          ("manifest.sig", signature)):
        _write(directory / name, payload)
    return dict(report, integrity="signed")


def verify_archive(directory: Path, *, trusted_key: Path) -> dict:
    """Reconstruct only the exact bytes covered by the externally verified signature."""
    directory = Path(directory)
    _require(not directory.is_symlink(), "Unexpected archive symlink")
    expected = _INVENTORY.copy()
    with os.scandir(directory) as entries:
        for entry in entries:
            _require(entry.name in expected, "Unexpected archive entry")
            expected.remove(entry.name)
    _require(not expected, "Missing archive file")
    manifest = _read(directory / "manifest.json", 4096)
    signature = _read(directory / "manifest.sig", 1024)
    _openssl(directory, trusted_key, manifest, signature=signature)
    data = _read(directory / "snapshot.json", _MAX_JSON)
    _require(manifest == _manifest(data), "Manifest or snapshot mismatch")
    public = _public(_json(data))
    _require(_encode(public) == data, "Unsupported snapshot fields or encoding")
    return dict(_review(public), integrity="verified")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sign = commands.add_parser("export")
    sign.add_argument("snapshot", type=Path)
    sign.add_argument("directory", type=Path)
    sign.add_argument("--signing-key", type=Path, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    verify.add_argument("--trusted-key", type=Path, required=True)
    verify.add_argument("--console", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            report = export_archive(_json(_read(args.snapshot, _MAX_JSON)), args.directory,
                                    signing_key=args.signing_key)
        else:
            report = verify_archive(args.directory, trusted_key=args.trusted_key)
            if args.console:
                from .console import render
                _require(not args.console.resolve().is_relative_to(args.directory.resolve()),
                         "Save the Console outside the archive")
                marker = '<main class="wrap">'
                banner = ('<section class="pilot" aria-label="Archive verification">'
                          f'<strong>Evidence {report["completeness"]}</strong>'
                          '<span>Signature verified offline · Target effect unknown</span>')
                if report["gaps"]:
                    banner += '<ul class="caution">' + "".join(
                        f"<li>{escape(g)}</li>" for g in report["gaps"]) + "</ul>"
                html = render(report["snapshot"])
                _require(marker in html, "Unsupported Console layout")
                _write(args.console, html.replace(marker, marker + banner + "</section>", 1).encode())
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
        reason = str(exc) if isinstance(exc, ArchiveError) else "Check files, keys and OpenSSL"
        print(json.dumps(dict(integrity="unverified", completeness="unknown", error=reason)))
        return 2
    del report["snapshot"]
    print(json.dumps(report))
    return 1 if report["gaps"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
