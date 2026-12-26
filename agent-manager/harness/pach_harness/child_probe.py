"""Operator-only native exercise for the fixed a1, a4 and a6 report scopes."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import uuid

from . import coexist, native_access, native_dispatch, native_pilot, native_setup, pach_auth as auth
from .child_handles import ChildHandles
from .live_pach import LivePach, RobotCredentials, _PILOT, _encode, _sha
from .native_identity import Principal
from .pach_auth import _require
from .pilot import TRANSFORM


_REPORTS = {
    "a4": b"Capacity: two requested replicas at 250m each need 500m.\n",
    "a6": b"Inventory: the example project has 400m free.\n",
}
_LIMIT = sum(map(len, _REPORTS.values()))
_WRITER = auth._READER | {"REPO_WRITE", "REPO_DELETE_COMMIT", "REPO_CREATE_BRANCH",
                          "REPO_DELETE_BRANCH", "REPO_ADD_PIPELINE_WRITER"}


def _client(cli, credentials):
    return LivePach(_PILOT, project=credentials.project, image=TRANSFORM, node="desktop-worker",
                    pachctl=cli, credentials=credentials)


def _identity(robot, actor):
    return Principal(robot.principal, "synthetic", robot.project,
                     "manager" if actor == "a1" else "worker", robot.principal)


def _check_roles(client, allowed, *, pipeline):
    project = auth._object(client._cmd("inspect", "project", client.project, "--raw"))
    _require(project["project"] == dict(name=client.project), "unexpected_project")
    auth._permissions(project, None, set())
    expected = ("evidence-a4", "evidence-a6")
    if pipeline:
        expected += ("tasks", "review-notes")
    for repo in expected:
        info = auth._object(client._cmd("inspect", "repo", repo, "--raw"))
        _require(info["repo"] == client._ref(repo, "")["repo"], "unexpected_repo")
        role = allowed.get(repo)
        auth._permissions(info, role, {"repoWriter": _WRITER, "repoReader": auth._READER, None: set()}[role])


def _probe(cli, robot, row, *, permitted):
    target = native_access._validate(dict(project=robot.project, **{k: row[k] for k in
                                     ("repo", "path", "commit", "sha256")}))
    robot._verify(cli)
    token, name = robot.session_token, robot.principal
    pfs = native_access._pfs(cli, token, name, target, permitted)
    s3 = native_access._s3(token, name, target)
    _require(pfs == s3 == ("verified" if permitted else "forbidden"), "access_not_confirmed")


@contextmanager
def _writer_grant(cli, admin, robot, repo):
    def set_role(role):
        auth._read(cli, "auth", "set", "repo", repo, role, robot.principal,
                   "--project", robot.project, token=admin)
    try:
        set_role("repoWriter")
        yield
    finally:
        set_role("none")


def _publish(client, ledger, caller, actor, body, directory):
    row = ledger.reserve(caller, actor, body)
    _require(row["new"] is True and row["owner"] == actor and row["repo"] == "evidence-" + actor
             and row["path"] == "/report.md" and row["state"] == "pending" and row["commit"] is None
             and (row["size"], row["sha256"]) == (len(body), _sha(body)), "unverified_reservation")
    # Separate private checkpoint for reconciliation after StartCommit. Never
    # retry a pending handle, even if the commit checkpoint is absent.
    recorded = []

    def checkpoint(project, _spec, repo, commit, size, sha256):
        _require((project, repo, size, sha256) == (client.project, row["repo"], len(body), row["sha256"]),
                 "binding_changed")
        coexist._save(directory, actor + "-input.json",
                      dict(project=project, repo=repo, commit=commit, path=row["path"],
                           size=size, sha256=sha256, handle_id=row["handle_id"]))
        recorded.append(commit)

    client.before_upload = checkpoint
    commit = client._write(row["repo"], row["path"], body)
    _require(recorded == [commit], "input_checkpoint_missing")
    _, verified = client._read(row["repo"], commit, row["path"], (len(body), row["sha256"]))
    return ledger.confirm(caller, actor, row["handle_id"], commit, verified)


def _expect_denied(error, function, *args):
    try:
        function(*args)
    except error:
        return
    raise auth.Blocked("expected_denial_missing")


def _manifest(options):
    return dict(options, actors={a: list(pair) for a, pair in options["actors"].items()})


def _restore(directory, pin, parent):
    """Receive the trusted admission digest separately from the on-disk copy."""
    data = native_pilot._private(directory / "admission.json")
    _require(data.keys() == {"actors", "budget", "tenant", "project", "run_id"}
             and _sha(_encode(data)) == pin and data["tenant"] == "synthetic"
             and data["project"] == directory.name == parent.project
             and data["budget"] == _LIMIT and type(data["actors"]) is dict
             and set(data["actors"]) == {"a1", *_REPORTS}, "admission_changed")
    actors = {}
    for actor, pair in data["actors"].items():
        _require(type(pair) is list and len(pair) == 2 and type(pair[0]) is str
                 and pair[1] == (None if actor == "a1" else "a1"), "invalid_actor_binding")
        actors[actor] = tuple(pair)
    _require(actors["a1"][0] == parent.principal, "parent_changed")
    return dict(data, actors=actors)


def resolve(directory, options, cli, parent, handle_id):
    """On every lookup, require both local authority and fresh native access."""
    ledger = ChildHandles(directory / "handles.db", **options)
    row = ledger.resolve(_identity(parent, "a1"), "a1", handle_id)
    client = _client(cli, parent)
    _require(row["owner"] in _REPORTS and row["repo"] == "evidence-" + row["owner"]
             and row["path"] == "/report.md" and row["handle_id"] == handle_id
             and row["state"] == "verified", "invalid_handle")
    _, body = client._read(row["repo"], row["commit"], row["path"], (row["size"], row["sha256"]))
    _require(body == _REPORTS[row["owner"]], "wrong_source")
    return dict(row, tenant=options["tenant"], project=parent.project, run_id=options["run_id"], actor="a1"), body


def _publish_reports(directory, options, cli, robots):
    db = directory / "handles.db"
    rows = {}
    for actor, content in _REPORTS.items():
        robot = robots[actor]
        ledger = ChildHandles(db, initialize=not rows, **options)
        caller = _identity(robot, actor)
        if rows:
            # Individually this is below the file limit. The other child's
            # completed publication must still count after the ledger reopens.
            try:
                ledger.reserve(caller, actor, content + b"!")
            except ValueError as error:
                _require(str(error) == "budget_exhausted", "unexpected_budget_denial")
            else:
                raise auth.Blocked("cumulative_budget_not_enforced")
        rows[actor] = _publish(_client(cli, robot), ledger, caller, actor, content, directory)
        again = ChildHandles(db, **options).reserve(caller, actor, content)
        _require(again.pop("new") is False and again == rows[actor], "retry_changed_receipt")
    _require(ChildHandles(db, **options).usage() == _LIMIT, "wrong_usage")
    return rows


def _exercise(directory, cli, deployment, admin, writer, publisher, job):
    project = publisher.project
    repos = ["evidence-" + name for name in _REPORTS]
    for repo in repos:
        auth._read(cli, "create", "repo", repo, "--project", project, token=admin)
        acl = auth._read(cli, "auth", "get", "repo", repo, "--project", project, token=admin)
        _require(acl.splitlines() == ["pach:root: [repoOwner]"], "unexpected_owner")
    with ExitStack() as sessions:
        robots = {}
        for actor in ("a1", *_REPORTS):
            principal, token = sessions.enter_context(native_pilot.robot(cli, admin))
            robots[actor] = RobotCredentials(project=project, deployment_id=deployment,
                                              principal=principal, session_token=token)
        _require(len({r.principal for r in (*robots.values(), publisher)}) == 4, "principal_collision")
        options = dict(tenant="synthetic", project=project, run_id=uuid.uuid4().hex, budget=_LIMIT,
                       actors={a: (r.principal, None if a == "a1" else "a1") for a, r in robots.items()})
        coexist._save(directory, "admission.json", _manifest(options))
        parent = robots["a1"]
        with ExitStack() as grants:
            for actor in _REPORTS:
                repo = "evidence-" + actor
                grants.enter_context(_writer_grant(cli, admin, robots[actor], repo))
                grants.enter_context(native_pilot._grant(cli, admin, parent.principal,
                                                         dict(project=project, repo=repo)))
            for actor in _REPORTS:
                _check_roles(_client(cli, robots[actor]), {"evidence-" + actor: "repoWriter"},
                             pipeline=job is not None)
            _check_roles(_client(cli, parent), {repo: "repoReader" for repo in repos},
                         pipeline=job is not None)
            rows = _publish_reports(directory, options, cli, robots)
            ledger = ChildHandles(directory / "handles.db", **options)
            for actor, row in rows.items():
                sibling = "a6" if actor == "a4" else "a4"
                _expect_denied(PermissionError, ledger.resolve, _identity(robots[sibling], sibling),
                               sibling, row["handle_id"])
                _probe(cli, robots[sibling], row, permitted=False)
                _probe(cli, robots[actor], row, permitted=True)
                _probe(cli, parent, row, permitted=True)
                resolve(directory, options, cli, parent, row["handle_id"])
            result = {} if job is None else job(directory, options, cli, parent, publisher, writer, rows)
        # Prove grant removal while all three sessions still authenticate.
        for actor, row in rows.items():
            _probe(cli, robots[actor], row, permitted=False)
            _probe(cli, parent, row, permitted=False)
        for robot in robots.values():
            robot._verify(cli)
    return dict(reports=[{k: row[k] for k in ("owner", "repo", "path", "commit", "size", "sha256")}
                         for row in rows.values()], budget_bytes=_LIMIT, charged_bytes=ledger.usage(),
                over_budget_denied_after_reopen=True, distinct_principals=4,
                owner_and_parent_reads_per_interface=4, sibling_denials_per_interface=2,
                after_removal_denials_per_interface=4, interfaces=["PFS", "S3"],
                sibling_handle_denials=2, **result)


def run(root, project, *, job=None):
    directory = root / project
    _require(native_dispatch._TREE.fullmatch(project) and not os.path.lexists(directory),
             "fresh_project_required")
    cli, deployment, admin = native_pilot._admin(root)
    existing = {obj["project"]["name"] for obj in native_setup._objects(
        auth._read(cli, "list", "project", "--raw", token=admin))}
    _require("default" in existing and project not in existing, "fresh_project_required")
    directory.mkdir(mode=0o700)
    with native_dispatch.session(root, project, provision=True, reports=True) as publisher:
        _require(publisher.deployment_id == deployment, "deployment_changed")
        coexist._save(directory, "native-tree.json", dict(project=project, schema=1))
        writer = _client(cli, publisher)
        if job is not None:
            writer.provision(existing_project=True)
        data = _exercise(directory, cli, deployment, admin, writer, publisher, job)

    # Check final explicit bindings independently rather than inferring them
    # from successful mutation replies. Retain the project and audit commits.
    for repo in ("evidence-a4", "evidence-a6"):
        raw = auth._read(cli, "auth", "get", "repo", repo, "--project", project, token=admin)
        _require(raw.splitlines() == ["pach:root: [repoOwner]"], "unconfirmed_cleanup")
    raw = auth._read(cli, "auth", "get", "project", project, token=admin)
    _require(raw.splitlines() == ["pach:root: [projectOwner]"], "unconfirmed_cleanup")
    report = dict(status="verified", schema=1, project=project, temporary_sessions_revoked=True,
                  target_effect="unknown", **data)
    coexist._save(directory, "child-probe.json", report)
    return report


def main(argv=None, *, job=None):
    os.umask(0o077)
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native", required=True, action="store_true")
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        report = run(args.runtime.resolve(strict=True), args.project, job=job)
    except auth.Blocked as exc:
        report = dict(status="blocked", reason=str(exc))
    except (Exception, KeyboardInterrupt):
        report = dict(status="blocked", reason="unverified_handles_or_cleanup")
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
