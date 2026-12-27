"""Trusted driver for a graph of immutable, data-only native agent transforms.

The PFS file is data only. Neither the model nor the sandbox controls a command,
image, resource name, endpoint or Pachyderm credential. Chat is a single writer.
"""
from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .models import parse_json
from .chat_graph import agent_names, graph


_PROJECT = "pam-chat"
_ID = re.compile(r"[0-9a-f]{32}")
_PATH = "/turn.json"
_IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
_COMMAND = ("cd /pfs/turns && cat turn.json > /pfs/out/turn.json && "
            "sha256sum turn.json > /pfs/out/digest.txt && wc -l -w -c turn.json > /pfs/out/statistics.txt")


class PipelineError(RuntimeError):
    """Safe to show in a conversation. Never include upstream diagnostics."""


def _check(value, message="Pachyderm returned unexpected conversation metadata."):
    if not value:
        raise PipelineError(message)


def _spec(cid):
    resources = dict(cpu=0.05, memory="128Mi", disk="128Mi")
    return dict(
        pipeline=dict(name="run-" + cid[:16], project=dict(name=_PROJECT)),
        description="Harness conversation " + cid, autoscaling=True,
        transform=dict(image=_IMAGE, cmd=["/bin/sh", "-ec", _COMMAND]),
        input=dict(pfs=dict(project=_PROJECT, repo="in-" + cid[:16], repoType="user",
                            name="turns", branch="master", glob=_PATH)),
        parallelismSpec=dict(constant="1"), outputBranch="master", datumTries="1", reprocessSpec="every_job",
        schedulingSpec=dict(nodeSelector={"kubernetes.io/hostname": "desktop-worker"}),
        resourceRequests=resources, sidecarResourceRequests=resources.copy())


def _repo(name, kind="user", *, project=_PROJECT):
    return dict(name=name, type=kind, project=dict(name=project))


def _identity(ref, repo, kind="user", *, project=_PROJECT):
    _check(type(ref) is dict and ref.get("repo") == _repo(repo, kind, project=project)
           and type(ref.get("id")) is str and _ID.fullmatch(ref["id"]))
    return ref["id"]


def _json(raw):
    try:
        result = parse_json(raw.decode() if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError, RecursionError):
        raise PipelineError("Malformed conversation data or Pachyderm response.") from None
    _check(type(result) is dict)
    return result


def _objects(raw):
    """pachctl list --raw emits adjacent JSON objects, including zero for an empty list."""
    decoder = json.JSONDecoder()
    try:
        text = raw.decode()
        i = 0
        while i < len(text):
            if text[i].isspace():
                i += 1
                continue
            _, end = decoder.raw_decode(text, i)
            yield _json(text[i:end])
            i = end
    except (ValueError, RecursionError):
        raise PipelineError("Invalid Pachyderm inventory.") from None


class ChatPPS:
    def __init__(self, cli: Path, config: Path, *, project=_PROJECT):
        self.project = project
        self._cli, self._config = Path(cli), Path(config)
        _check(self._cli.is_absolute() and self._config.is_absolute(), "Check the chat publisher configuration.")

    def _call(self, *args, data=b""):
        return self._run(*args, "--project", self.project, data=data)

    def _run(self, *args, data=b""):
        # Cluster inspection and authentication commands have no --project flag.
        cmd = [str(self._cli), "--no-color", *args]
        try:
            with TemporaryDirectory() as home:
                return subprocess.run(cmd, input=data, cwd=home, capture_output=True, check=True,
                                      timeout=180 if args[:2] == ("wait", "job") else 20,
                                      env={"HOME": home, "PACH_CONFIG": str(self._config)}).stdout
        except (OSError, subprocess.SubprocessError):
            raise PipelineError("Pachyderm operation unavailable. Check the chat publisher and project.") from None

    def _revision(self, spec):
        name = spec["pipeline"]["name"]
        info = _json(self._call("inspect", "pipeline", name, "--raw"))
        _check(info.get("pipeline") == spec["pipeline"] and info.get("version") == "1"
               and info.get("type") == "PIPELINE_TYPE_TRANSFORM" and not info.get("stopped")
               and _json(info.get("effective_spec_json")) == spec,
               "Conversation pipeline is stopped or its definition has changed.")
        return _identity(info.get("spec_commit"), name, "spec", project=self.project)

    def _existing(self, repo, tid, revision):
        # Pin prior input commits to the same revision. Never write again after an
        # ambiguous start/upload. A repeated delivery may only verify its old bytes.
        found = None
        for row in _objects(self._call("list", "commit", repo, "--origin", "user", "--raw")):
            commit = _identity(row.get("commit"), repo, project=self.project)
            description = row.get("description", "")
            _check(row.get("finished") and not row.get("error") and type(description) is str
                   and re.fullmatch(r"Harness turn [0-9a-f]{32} " + revision, description),
                   "Unexpected or unfinished input. Inspect the original conversation commit.")
            if description == f"Harness turn {tid} {revision}":
                _check(found is None, "Multiple commits for the same turn. Inspect the original job.")
                found = commit
        return found

    def _finished(self, repo, commit):
        info = _json(self._call("wait", "commit", f"{repo}@{commit}", "--raw"))
        _check(_identity(info.get("commit"), repo, project=self.project) == commit
               and info.get("finished") and not info.get("error"))
        return info

    def _verify_job(self, spec, revision, commit, version="1"):
        name = spec["pipeline"]["name"]
        job = _json(self._call("wait", "job", f"{name}@{commit}", "--raw"))
        inputs = spec["input"].get("cross", [spec["input"]])
        expected = []
        for item in inputs:
            pfs = item["pfs"]
            expected.append(dict(pfs=dict(project=self.project, repo=pfs["repo"], repo_type="user",
                                          name=pfs["name"], branch="master", glob=pfs["glob"], commit=commit)))
        details = job.get("details")
        _check(job.get("job") == dict(id=commit, pipeline=spec["pipeline"])
               and job.get("state") == "JOB_SUCCESS" and job.get("finished") and job.get("pipeline_version") == version
               and job.get("data_processed") == job.get("data_total") == "1"
               and all(job.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered"))
               and _identity(job.get("output_commit"), name, project=self.project) == commit and type(details) is dict
               and details.get("input") == (expected[0] if len(expected) == 1 else {"cross": expected}))
        parents = self._finished(name, commit).get("direct_provenance")
        required = [dict(repo=_repo(i["pfs"]["repo"], project=self.project), id=commit) for i in inputs]
        required.append(dict(repo=_repo(name, "spec", project=self.project), id=revision))
        _check(type(parents) is list and len(parents) == len(required)
               and all(type(p) is dict for p in parents)
               and all(any(p.get("repo") == row["repo"] and p.get("id") == row["id"] for p in parents)
                       for row in required))

    def _prepare(self, repo, description, specs, progress):
        existing = set()
        _check(all(s["pipeline"]["project"] == {"name": self.project} for s in specs.values()))
        wanted = {repo} | {s["pipeline"]["name"] for s in specs.values()}
        for row in _objects(self._call("list", "repo", "--raw")):
            ref = row.get("repo")
            _check(type(ref) is dict)
            name = ref.get("name")
            _check(type(name) is str)
            if name in wanted:
                grants = row.get("auth_info") or {}
                _check(ref == _repo(name, project=self.project) and name not in existing and type(grants) is dict
                       and type(grants.get("roles")) is list and "repoOwner" in grants["roles"]
                       and (name != repo or row.get("description") == description),
                       "Agent repository ownership or identity changed.")
                existing.add(name)
        _check(not existing or existing == wanted, "Incomplete agent graph. Inspect the conversation repositories.")
        if not existing:
            self._call("create", "repo", repo, "--description", description)
        revisions = {}
        for key, spec in specs.items():
            if not existing:
                data = json.dumps(spec).encode()
                create = ("create", "pipeline", "--file", "-")
                _check(_json(self._call(*create, "--dry-run", "--raw", data=data)) == spec,
                       "Unexpected agent pipeline defaults.")
                self._call(*create, data=data)
            revisions[key] = self._revision(spec)
            progress(spec["pipeline"]["name"])
        return revisions

    def publish(self, cid: str, tid: str, payload: bytes, progress) -> dict:
        _check(all(type(v) is str and _ID.fullmatch(v) for v in (cid, tid))
               and type(payload) is bytes and 0 < len(payload) <= 1 << 20,
               "Invalid conversation, turn or packet.")
        packet = _json(payload)
        try:
            _check(packet["conversation_id"] == cid and packet["turn_id"] == tid)
            nodes = packet["nodes"]
            steps = graph(cid, nodes)
            _check(nodes[0]["id"] == tid + ":input" and nodes[-1]["id"] == tid + ":answer")
            _check(all(n["status"] == "completed" or
                       (n["id"] == tid + ":sandbox" and n["status"] == "failed") for n in nodes))
            names = agent_names(cid, nodes)
            repo = "in-" + names["answer"].removeprefix("assistant-")
            description = f"Harness conversation {cid} graph {repo}"
            records = {key: _record(packet, steps[key][2]) for key in sorted(names, key=names.get)}
            bundle = b"".join(records.values())
            specs = _specs(repo, description, steps, names, list(records))
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            raise PipelineError("Invalid agent graph or packet.") from None
        info = dict(agents={key: dict(project=_PROJECT, repo=name, pipeline=name, path="/agent.json",
                                      verified=False) for key, name in names.items()})

        def report(message):
            progress(message, deepcopy(info))

        progress(f"Preparing {len(names)} agent pipelines.", {})
        revisions = self._prepare(repo, description, specs, lambda name: progress(f"Ready · {name}", {}))
        report("Agent pipeline definitions verified.")
        # Pin the entire set of revisions. The same turn can only verify an existing commit.
        fingerprint = sha256(json.dumps(sorted(revisions.values())).encode()).hexdigest()[:32]
        commit = self._existing(repo, tid, fingerprint)
        if commit is None:
            report("Publishing the turn and agent records to PFS.")
            try:
                raw = self._call("start", "commit", repo + "@master", "--message", f"Harness turn {tid} {fingerprint}")
                commit = raw.decode("ascii").strip()
                _check(_ID.fullmatch(commit))
                for path, data in ((_PATH, payload), ("/agents.jsonl", bundle)):
                    self._call("put", "file", f"{repo}@{commit}:{path}", "--file", "-", data=data)
                self._call("finish", "commit", f"{repo}@{commit}")
            except (PipelineError, UnicodeError):
                raise PipelineError(f"Publication unconfirmed. Inspect {repo} for turn {tid} before retrying.") from None
        for link in info["agents"].values():
            link.update(commit=commit, job=commit)
        report("Waiting for the agent jobs.")
        name = repo
        try:
            self._finished(repo, commit)
            _check(self._call("get", "file", f"{repo}@{commit}:{_PATH}") == payload)
            _check(self._call("get", "file", f"{repo}@{commit}:/agents.jsonl") == bundle)
            for key, spec in specs.items():
                name = names[key]
                self._verify_job(spec, revisions[key], commit)
                output = self._call("get", "file", f"{name}@{commit}:/agent.json")
                text = self._call("get", "file", f"{name}@{commit}:/output.txt")
                digest = self._call("get", "file", f"{name}@{commit}:/digest.txt")
                _check(output == records[key] and text == steps[key][2]["text"].encode()
                       and digest == _digest(output, bundle, text))
                _check(self._revision(spec) == revisions[key])
                info["agents"][key]["verified"] = True
                report(f"Verified · {name}")
        except PipelineError:
            raise PipelineError(f"Turn committed. Check {name} at {commit} and its output before retrying.") from None
        return info

    def legacy_turn(self, cid, tid, commit):
        """Read a prior single-pipeline turn only after verifying its original job and digest."""
        _check(all(type(x) is str and _ID.fullmatch(x) for x in (cid, tid, commit)))
        spec = _spec(cid)
        name, repo = spec["pipeline"]["name"], spec["input"]["pfs"]["repo"]
        revision = self._revision(spec)
        _check(self._existing(repo, tid, revision) == commit)
        self._finished(repo, commit)
        self._verify_job(spec, revision, commit)
        payload = self._call("get", "file", f"{repo}@{commit}:{_PATH}")
        _check(self._call("get", "file", f"{name}@{commit}:{_PATH}") == payload)
        digest = self._call("get", "file", f"{name}@{commit}:/digest.txt")
        _check(digest == (sha256(payload).hexdigest() + "  turn.json\n").encode())
        return payload


def _record(packet, node):
    # The first field has a fixed, quote-free alphabet. BusyBox can recover
    # arbitrary UTF-8 (including trailing newlines) without interpreting it.
    _check(type(node["text"]) is str and node["text"].strip())
    data = dict(body_b64=b64encode(node["text"].encode()).decode("ascii"),
                conversation_id=packet["conversation_id"], turn_id=packet["turn_id"],
                model=packet["model"], node=node)
    return json.dumps(data, ensure_ascii=False, sort_keys=True).encode() + b"\n"


def _digest(record, bundle, text):
    return (sha256(record).hexdigest() + "  agent.json\n" +
            sha256(bundle).hexdigest() + "  agents.jsonl\n" +
            sha256(text).hexdigest() + "  output.txt\n").encode()


def _specs(repo, description, steps, names, order):
    specs = {}
    # The one-core pilot can schedule seven pairs of worker and sidecar together.
    resources = dict(cpu=0.02, memory="128Mi", disk="128Mi")
    for key, (_, parents, _) in steps.items():
        sources = sorted(repo if p == "input" else names[p] for p in parents)
        inputs = [dict(pfs=dict(project=_PROJECT, repo=source, repoType="user", name=f"p{i}",
                                branch="master", glob="/agents.jsonl")) for i, source in enumerate(sources)]
        # Fixed, numbered data projection. Never invoke a model, parse a shell fragment or
        # execute code in a credentialed PPS worker. All fan-in branches must agree.
        command = ["cd /pfs/out", "cat /pfs/p0/agents.jsonl > agents.jsonl"]
        command += [f"cmp agents.jsonl /pfs/p{i}/agents.jsonl" for i in range(1, len(sources))]
        command += [f"sed -n '{order.index(key) + 1}p' agents.jsonl > agent.json",
                    "test -s agent.json", """cut -d '"' -f4 agent.json | base64 -d > output.txt""",
                    "test -s output.txt", "sha256sum agent.json agents.jsonl output.txt > digest.txt"]
        specs[key] = dict(
            pipeline=dict(name=names[key], project=dict(name=_PROJECT)),
            description=description + " · " + steps[key][2]["label"], autoscaling=True,
            transform=dict(image=_IMAGE, cmd=["/bin/sh", "-ec", " && ".join(command)]),
            input=inputs[0] if len(inputs) == 1 else dict(cross=inputs),
            parallelismSpec=dict(constant="1"), outputBranch="master", datumTries="1", reprocessSpec="every_job",
            schedulingSpec=dict(nodeSelector={"kubernetes.io/hostname": "desktop-worker"}),
            resourceRequests=resources.copy(), sidecarResourceRequests=resources.copy())
    return specs
