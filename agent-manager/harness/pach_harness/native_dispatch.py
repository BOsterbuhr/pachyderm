"""Short-lived, project-scoped native sessions on the trusted pilot host."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import subprocess
import time

from . import native_pilot as pilot
from .live_pach import RobotCredentials
from .pach_auth import _Parser, _read, _require, Blocked


def _remove_created_grants(cli, admin, principal, project):
    """Remove explicit creator bindings left behind by PFS after a synthetic run."""
    expected = {"tasks", "review-notes"}
    if _TREE.fullmatch(project):
        expected.update(("evidence-a1", "evidence-a4", "evidence-a6"))
    raw = _read(cli, "list", "repo", "--project", project, "--raw", token=admin).strip()
    found = []
    decoder = json.JSONDecoder()
    while raw:
        item, end = decoder.raw_decode(raw)
        raw = raw[end:].lstrip()
        ref = item["repo"]
        _require(ref["project"] == {"name": project} and ref["type"] == "user"
                 and ref["name"] in expected, "unexpected_project_repo")
        found.append(ref["name"])
    with ExitStack() as cleanup:
        for repo in found:
            acl = _read(cli, "auth", "get", "repo", repo, "--project", project, token=admin)
            if any(line.startswith(principal + ": ") for line in acl.splitlines()):
                cleanup.callback(_read, cli, "auth", "set", "repo", repo, "none", principal,
                                 "--project", project, token=admin)


_TREE = re.compile(r"pam-tree-[0-9a-f]{10}")


def _stop_created_pipeline(root, project):
    # Registered before provisioning for this newly created project only.
    # Do not rely on an unexpired writer or a successful create response.
    cli, _, admin = pilot._admin(root)

    def inspect():
        raw = _read(cli, "list", "pipeline", "--project", project, "--raw", token=admin).strip()
        if not raw:
            return None
        item = pilot.auth._object(raw)
        _require(item.get("pipeline") == {"project": {"name": project}, "name": "review-notes"}
                 and item.get("version") == "1", "unexpected_pipeline")
        return item
    current = inspect()
    if current is None:
        return
    if not current.get("stopped"):
        _read(cli, "stop", "pipeline", "review-notes", "--project", project, token=admin)
    for _ in range(30):
        current = inspect()
        if current and current.get("stopped") is True and current.get("state") == "PIPELINE_PAUSED":
            return
        time.sleep(1)
    raise Blocked("stop_unconfirmed")


@contextmanager
def session(root, project, *, provision=False, reports=False):
    """New projects get a writer. Existing ones get readers for the exact evidence set."""
    _require((project == "pam-live-03" and reports and not provision)
             or (reports and _TREE.fullmatch(project))
             or (re.fullmatch(r"pam-d-[a-f0-9]{10}", project) and not reports),
             "unsupported_native_project")
    cli, deployment, admin = pilot._admin(root)
    if provision:
        _read(cli, "create", "project", project, token=admin)
    with pilot.robot(cli, admin) as (subject, token), ExitStack() as cleanup:
        if provision:
            cleanup.callback(_read, cli, "auth", "set", "project", project, "none", subject, token=admin)
            _read(cli, "auth", "set", "project", project, "projectWriter", subject, token=admin)
            cleanup.callback(_remove_created_grants, cli, admin, subject, project)
            cleanup.callback(_stop_created_pipeline, root, project)
        else:
            repos = ["tasks", "review-notes"]
            if reports:
                repos.extend(["evidence-a1", "evidence-a4", "evidence-a6"])
            for repo in repos:
                cleanup.enter_context(pilot._grant(cli, admin, subject, dict(project=project, repo=repo)))
        yield RobotCredentials(project=project, deployment_id=deployment,
                               principal=subject, session_token=token)


def _tree_snapshot(root, project):
    from .archive import _public, _review
    directory = root / project
    _require(_TREE.fullmatch(project) and not directory.is_symlink(), "invalid_tree")
    snapshot = pilot._private(directory / "snapshot.json", limit=256 * 1024)
    _require(snapshot.get("mode") == "live-pilot" and snapshot["project"] == project and not _review(_public(snapshot))["gaps"]
             and len(snapshot["agents"]) == 6 and len(snapshot["jobs"]) == 3 and len(snapshot["artifacts"]) == 6
             and all(a["status"] == "completed" for a in snapshot["agents"]), "incomplete_tree")
    return snapshot


def _compare(snapshot, observed):
    reports = [f for f in snapshot["artifacts"] if f["path"] == "/report.md"]
    outputs = [f for f in snapshot["artifacts"] if f["path"] == "/task.json"]
    jobs = snapshot["jobs"]
    _require(observed["project"] == snapshot["project"] and observed["run_id"] == snapshot["run_id"]
             and len(reports) == len(outputs) == len(jobs) == 3
             and observed["verified_reports"] == [f["commit"] for f in reports]
             and observed["verified_jobs"] == [j["input_commit"] for j in jobs]
             and all(j["spec_commit"] == observed["spec_commit"] for j in jobs)
             and [(f["commit"], f["digest"], f["agent_id"]) for f in outputs] ==
                 [(j["output_commit"], j["sha256"], j["agent_id"]) for j in jobs],
             "readback_changed")
    expected = {f["commit"]: (f["repo"], f["agent_id"], f["digest"]) for f in reports}
    expected.update({j["input_commit"]: ("tasks", j["agent_id"], j["sha256"]) for j in jobs})
    _require(len(expected) == 6 and observed["verified_bindings"] == expected, "digest_mismatch")


def readback(root, project="pam-live-03"):
    from .pilot import TRANSFORM
    from .reconcile import Observer
    with session(root, project, reports=True) as credentials:
        client = Observer("grpc://127.0.0.1:30650", project=project, image=TRANSFORM,
                          node="desktop-worker", pachctl=root / "bin/pachctl", credentials=credentials)
        observed = client.reconcile(root / project, include_bindings=project != "pam-live-03")
        if project == "pam-live-03":
            expected = Path(__file__).resolve().parents[2] / "evidence/readback.json"
            _require(observed == json.loads(expected.read_bytes()), "readback_changed")
        else:
            snapshot = _tree_snapshot(root, project)
            _compare(snapshot, observed)
    return dict(project=project, reports=len(observed["verified_reports"]),
                jobs=len(observed["verified_jobs"]), matched=True, session_revoked=True)


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--readback", action="store_true", required=True)
    parser.add_argument("--tree", help="Completed native pilot project")
    options = parser.parse_args(argv)
    try:
        root = options.runtime.resolve(strict=True)
        if options.tree is not None:
            _tree_snapshot(root, options.tree)
        print(json.dumps(readback(root, options.tree or "pam-live-03")))
    except (Blocked, KeyError, ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("Native readback incomplete. Check grants and the original binding.") from None


if __name__ == "__main__":
    main()
