"""Opt-in v1 to v2 BusyBox copy exercise on one fresh authenticated pilot project."""

from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import time

from . import coexist, native_access, native_dispatch, native_pilot, native_setup, observer_mutation
from . import pach_auth as auth
from .live_pach import LivePach, RobotCredentials, _PILOT, _encode, _id, _sha
from .pilot import TRANSFORM


_PIPE = "review-notes"
_UPDATE = ("update", "pipeline", "--file", "-")
_DESCRIPTION = "Synthetic copy revision 2"


class _Copy(LivePach):
    """Bound workload commands separately from cleanup on the trusted host."""

    def __init__(self, *args, deadline, **kwargs):
        self._deadline = deadline
        super().__init__(*args, **kwargs)

    def _cmd(self, *args, data=b""):
        self.timeout = min(self.timeout, self._deadline - time.monotonic())
        auth._require(self.timeout > 0, "probe_window_expired")
        return super()._cmd(*args, data=data)


def _stop(root, project, deployment):
    # Registered only after a successful create of this exact, fresh project.
    cli, current, admin = native_pilot._admin(root)
    auth._require(current == deployment, "deployment_changed")
    for attempt in range(31):
        raw = auth._read(cli, "list", "pipeline", "--project", project, "--raw", token=admin)
        if not raw.strip() and attempt == 0:
            return
        info = auth._object(raw)
        auth._require(info.get("pipeline") == dict(name=_PIPE, project=dict(name=project))
                      and info.get("version") in ("1", "2"), "unexpected_pipeline")
        if info.get("stopped") is True and info.get("state") == "PIPELINE_PAUSED":
            return
        if attempt == 0 and info.get("stopped", False) is False:
            auth._read(cli, "stop", "pipeline", _PIPE, "--project", project, token=admin)
        time.sleep(1)
    raise auth.Blocked("stop_unconfirmed")


@contextmanager
def _session(root, project, deployment, deadline, *, writer):
    cli, current, admin = native_pilot._admin(root)
    auth._require(current == deployment, "deployment_changed")
    with native_pilot.robot(cli, admin) as (principal, token), ExitStack() as cleanup:
        if writer:
            cleanup.callback(auth._read, cli, "auth", "set", "project", project, "none", principal,
                             token=admin)
            cleanup.callback(native_dispatch._remove_created_grants, cli, admin, principal, project)
            cleanup.callback(_stop, root, project, deployment)
            auth._read(cli, "auth", "set", "project", project, "projectWriter", principal, token=admin)
        else:
            for repo in ("tasks", _PIPE):
                cleanup.enter_context(native_pilot._grant(cli, admin, principal, dict(project=project, repo=repo)))
        robot = RobotCredentials(project=project, deployment_id=deployment, principal=principal,
                                 session_token=token)
        client = _Copy(_PILOT, project=project, image=TRANSFORM, node="desktop-worker",
                       pachctl=cli, credentials=robot, timeout=180, deadline=deadline)
        if not writer:
            info = auth._object(client._cmd("inspect", "project", project, "--raw"))
            auth._require(info["project"] == dict(name=project), "wrong_project")
            auth._permissions(info, None, set())
            for repo in ("tasks", _PIPE):
                info = auth._object(client._cmd("inspect", "repo", repo, "--raw"))
                auth._require(info["repo"] == client._ref(repo, "")["repo"], "wrong_repo")
                auth._permissions(info, "repoReader", auth._READER)
        yield client, robot


def _spec(client, version):
    return client._spec if version == 1 else dict(client._spec, description=_DESCRIPTION)


def _revision(client, version, *, historical=False, stopped=False):
    name = _PIPE + ("^" if historical else "")
    info = auth._object(client._cmd("inspect", "pipeline", name, "--raw"))
    spec = _id(info["spec_commit"]["id"])
    auth._require(info["pipeline"] == client._pipeline and info["version"] == str(version)
                  and info["type"] == "PIPELINE_TYPE_TRANSFORM"
                  and client._identity(info["spec_commit"]) == client._ref(_PIPE, spec, "spec")
                  and (historical or info.get("stopped", False) is stopped)
                  and _encode(auth._object(info["effective_spec_json"])) == _encode(_spec(client, version)),
                  "unexpected_revision")
    return spec


def _packet(client, version):
    return dict(schema=1, project=client.project, revision=version)


def _job(client, cid, version, spec, *, previous_input=None):
    """Check the immutable files, job version and exact provenance, including update-triggered work."""
    source = previous_input or cid
    raw = _encode(_packet(client, 1 if previous_input else version))
    binding = len(raw), _sha(raw)
    job = auth._object(client._cmd("wait", "job", f"{_PIPE}@{cid}", "--raw"))
    # JobInput uses the output commit-set ID. Actual PFS parents are checked separately.
    pfs = dict(client._spec["input"]["pfs"], commit=cid)
    pfs["repo_type"] = pfs.pop("repoType")
    auth._require(job["job"] == dict(id=cid, pipeline=client._pipeline)
                  and job["pipeline_version"] == str(version) and job["state"] == "JOB_SUCCESS"
                  and job.get("finished") and job["data_total"] == job["data_processed"] == "1"
                  and all(job.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered"))
                  and job["details"]["input"] == {"pfs": pfs}
                  and job["details"]["transform"] == client._spec["transform"]
                  and client._identity(job["output_commit"]) == client._ref(_PIPE, cid), "wrong_job")
    _, original = client._read("tasks", source, "/task.json", binding)
    output, copied = client._read(_PIPE, cid, "/task.json", binding)
    parents = [client._identity(ref) for ref in output["direct_provenance"]]
    auth._require(original == copied == raw and len(parents) == 2
                  and client._ref("tasks", source) in parents
                  and client._ref(_PIPE, spec, "spec") in parents, "wrong_output")
    return dict(pipeline_version=version, spec_commit=spec, spec_sha256=_sha(_encode(_spec(client, version))),
                input_commit=source, job=cid, output_commit=cid, sha256=binding[1],
                data_total=1, data_processed=1)


def _publish(client, directory, version, spec):
    raw = _encode(_packet(client, version))
    auth._require(_revision(client, version) == spec, "revision_changed")
    recorded = []

    def checkpoint(project, revision, repo, commit, size, sha256):
        auth._require((project, revision, repo, size, sha256) ==
                      (client.project, spec, "tasks", len(raw), _sha(raw)), "input_changed")
        coexist._save(directory, f"v{version}-input.json", dict(project=project, spec_commit=spec,
                      commit=_id(commit), repo=repo, size=size, sha256=sha256))
        recorded.append(commit)

    # LivePach.publish and wait are deliberately limited to version 1. Keep those
    # guards intact and use the version-aware checks here around the same PFS writer.
    client._spec_id = spec
    client.before_upload = checkpoint
    cid = _id(client._write("tasks", "/task.json", raw))
    auth._require(recorded == [cid] and cid != spec, "wrong_publication")
    receipt = _job(client, cid, version, spec)
    coexist._save(directory, f"v{version}-job.json", receipt)
    return receipt


def _deny_update(reader, robot):
    reader.probe()
    result = observer_mutation._write(reader.pachctl, robot.deployment_id, robot.session_token,
                                      reader.project, *_UPDATE, body=_encode(_spec(reader, 2)))
    denial = native_access._denial(robot.principal, dict(project=reader.project, repo=_PIPE), "REPO_WRITE")
    # pachctl wraps CreatePipelineV2 errors, including for update pipeline.
    auth._require(result.returncode == 1 and not result.stdout and any(
        result.stderr == (prefix + wrapper + rpc + denial + "\n").encode()
        for prefix in ("", "error: ") for wrapper in ("", "could not create pipeline: ")
        for rpc in ("", "rpc error: code = PermissionDenied desc = ")), "update_denial_unconfirmed")


def _history(client, first, second, *, stopped):
    old, new = first["spec_commit"], second["spec_commit"]
    auth._require(_revision(client, 2, stopped=stopped) == new
                  and _revision(client, 1, historical=True) == old, "history_changed")
    for row in (first, second):
        auth._require(_job(client, row["job"], row["pipeline_version"], row["spec_commit"]) == row,
                      "job_changed")
    # A bootstrap job can have zero datums. A spec-only update can copy the
    # pre-existing input again. Neither is the fresh version 2 submission.
    rows = {}
    raw = client._cmd("list", "job", "--expand", "--history", "all", "--raw")
    for info in native_setup._objects(raw.decode()):
        cid = _id(info["job"]["id"])
        version = "1" if cid in (old, first["job"]) else "2"
        count = "0" if cid == old else "1"
        auth._require(cid not in rows and info["job"]["pipeline"] == client._pipeline
                      and info["pipeline_version"] == version and info["state"] == "JOB_SUCCESS"
                      and info.get("data_total", "0") == info.get("data_processed", "0") == count
                      and all(info.get(k, "0") == "0" for k in ("data_failed", "data_skipped", "data_recovered")),
                      "unexpected_job")
        rows[cid] = version
    auth._require(set(rows) - {old, new} == {first["job"], second["job"]}, "job_inventory_changed")
    upgrade = _job(client, new, 2, new, previous_input=first["input_commit"]) if new in rows else None
    return dict(empty_bootstrap=old in rows, upgrade_job=upgrade)


def run(root, project):
    auth._require(native_dispatch._TREE.fullmatch(project) and not os.path.lexists(root / project),
                  "fresh_project_required")
    cli, deployment, admin = native_pilot._admin(root)
    versions = list(native_setup._objects(auth._read(cli, "version", "--raw", "--timeout", "5s")))
    auth._require(len(versions) == 2 and all(v.get("additional", "") == "" and
                  [v.get(k) for k in ("major", "minor", "micro")] == [2, 12, 2] for v in versions),
                  "version_mismatch")
    projects = {p["project"]["name"] for p in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=admin))}
    auth._require("default" in projects and project not in projects, "fresh_project_required")
    directory = root / project
    directory.mkdir(mode=0o700)
    auth._read(cli, "create", "project", project, token=admin)
    coexist._save(directory, "native-tree.json", dict(project=project, schema=1))
    deadline = time.monotonic() + 720
    with _session(root, project, deployment, deadline, writer=True) as (writer, robot):
        writer.provision(existing_project=True)
        old = _id(writer._spec_id)
        grants = coexist._grants(writer, robot)
        first = _publish(writer, directory, 1, old)
        with _session(root, project, deployment, deadline, writer=False) as (reader, limited):
            auth._require(limited.principal != robot.principal and _revision(reader, 1) == old
                          and _job(reader, first["job"], 1, old) == first, "reader_mismatch")
            _deny_update(reader, limited)
        spec = _spec(writer, 2)
        dry = auth._object(writer._cmd(*_UPDATE, "--dry-run", "--raw", data=_encode(spec)))
        auth._require(_encode(dry) == _encode(dict(spec, update=True)) and _revision(writer, 1) == old
                      and coexist._grants(writer, robot) == grants, "update_preflight_failed")
        writer._cmd(*_UPDATE, data=_encode(spec))  # Never retry an ambiguous revision change.
        new = _revision(writer, 2)
        auth._require(new not in (old, first["job"]) and coexist._grants(writer, robot) == grants,
                      "unexpected_upgrade")
        second = _publish(writer, directory, 2, new)
        auth._require(len({old, new, first["job"], second["job"]}) == 4
                      and first["sha256"] != second["sha256"], "reused_revision_or_job")
        inventory = _history(writer, first, second, stopped=False)
    with _session(root, project, deployment, deadline, writer=False) as (reader, fresh):
        auth._require(fresh.principal not in (robot.principal, limited.principal)
                      and _history(reader, first, second, stopped=True) == inventory, "readback_changed")
    report = dict(status="verified", project=project, pipeline=_PIPE, image=TRANSFORM,
                  jobs=[first, second], **inventory, historical_match=True, reader_update_denied=True,
                  stopped=True, sessions_revoked=True, target_effect="unknown")
    coexist._save(directory, "revision-probe.json", report)
    return report


def main(argv=None):
    os.umask(0o077)
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native", action="store_true", required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        result = run(args.runtime.resolve(strict=True), args.project)
    except auth.Blocked as exc:
        result = dict(status="blocked", reason=str(exc))
    except (Exception, KeyboardInterrupt):
        result = dict(status="blocked", reason="unverified_revision_or_cleanup")
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
