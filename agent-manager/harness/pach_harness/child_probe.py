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
_FILE_ROLE = "repoFileReader"
_FILE_PERMISSIONS = {"REPO_READ", "REPO_INSPECT_COMMIT", "REPO_LIST_COMMIT",
                     "REPO_LIST_BRANCH", "REPO_LIST_FILE", "REPO_INSPECT_FILE"}
_WRITER = auth._READER | {"REPO_WRITE", "REPO_DELETE_COMMIT", "REPO_CREATE_BRANCH",
                          "REPO_DELETE_BRANCH", "REPO_ADD_PIPELINE_WRITER"}
_GRANTS = {None: set(), "repoReader": auth._READER, _FILE_ROLE: _FILE_PERMISSIONS,
           "repoWriter": _WRITER, "repoOwner": _WRITER | {"REPO_MODIFY_BINDINGS", "REPO_DELETE"}}
_EVIDENCE = tuple("evidence-" + actor for actor in _REPORTS)


def _client(cli, credentials):
    return LivePach(_PILOT, project=credentials.project, image=TRANSFORM, node="desktop-worker",
                    pachctl=cli, credentials=credentials)


def _identity(robot, actor):
    return Principal(robot.principal, "synthetic", robot.project,
                     "manager" if actor == "a1" else "worker", robot.principal)


def _check_empty(client, kind, name):
    # Under restricted metadata the caller cannot inspect an ungranted
    # resource. Ask GetPermissions for this verified session itself.
    client.probe()
    flags = ("--project", client.project) if kind == "repo" else ()
    raw = auth._read(client.pachctl, "auth", "check", kind, name, *flags,
                     token=client._credentials.session_token)
    _require(raw == "Roles: []\nPermissions: []\n", "scope_mismatch")


def _check_roles(client, allowed, *, pipeline, publisher=False, restricted=False):
    if restricted:
        _check_empty(client, "project", client.project)
    else:
        project = auth._object(client._cmd("inspect", "project", client.project, "--raw"))
        _require(project["project"] == dict(name=client.project), "unexpected_project")
        if publisher:
            auth._permissions(project, "projectWriter", {"PROJECT_CREATE_REPO", "PROJECT_LIST_REPO"})
        else:
            auth._permissions(project, None, set())
    expected = _EVIDENCE
    if pipeline:
        expected += ("tasks", "review-notes")
    for repo in expected:
        role = allowed.get(repo)
        if restricted and role is None:
            _check_empty(client, "repo", repo)
            continue
        info = auth._object(client._cmd("inspect", "repo", repo, "--raw"))
        _require(info["repo"] == client._ref(repo, "")["repo"], "unexpected_repo")
        auth._permissions(info, role, _GRANTS[role])


def _check_publisher(client, *, pipeline):
    allowed = {"tasks": "repoOwner", "review-notes": "repoOwner"} if pipeline else {}
    _check_roles(client, allowed, pipeline=pipeline, publisher=True)


def _probe(cli, robot, row, *, permitted):
    target = native_access._validate(dict(project=robot.project, **{k: row[k] for k in
                                     ("repo", "path", "commit", "sha256")}))
    robot._verify(cli)
    token, name = robot.session_token, robot.principal
    pfs = native_access._pfs(cli, token, name, target, permitted)
    s3 = native_access._s3(token, name, target)
    _require(pfs == s3 == ("verified" if permitted else "forbidden"), "access_not_confirmed")


@contextmanager
def _repo_grant(cli, admin, robot, repo, role):
    _require(role in ("repoWriter", _FILE_ROLE) and repo in _EVIDENCE, "invalid_grant")

    def set_role(role):
        auth._read(cli, "auth", "set", "repo", repo, role, robot.principal,
                   "--project", robot.project, token=admin)
    try:
        set_role(role)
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


def _manifest(options, *, file_reader=False):
    data = dict(options, actors={a: list(pair) for a, pair in options["actors"].items()})
    if file_reader:
        data["parent_role"] = _FILE_ROLE
    return data


def _restore(directory, pin, parent, *, file_reader=False):
    """Receive the trusted admission digest separately from the on-disk copy."""
    data = native_pilot._private(directory / "admission.json")
    _require(_sha(_encode(data)) == pin and type(file_reader) is bool, "admission_changed")
    if file_reader:
        _require(data.pop("parent_role", None) == _FILE_ROLE, "admission_changed")
    _require(data.keys() == {"actors", "budget", "tenant", "project", "run_id"}
             and data["tenant"] == "synthetic"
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


def resolve(directory, options, cli, parent, handle_id, *, file_reader, pipeline):
    """On every lookup, require both local authority and fresh native access."""
    _require(type(file_reader) is bool and type(pipeline) is bool, "invalid_reader_mode")
    ledger = ChildHandles(directory / "handles.db", **options)
    row = ledger.resolve(_identity(parent, "a1"), "a1", handle_id)
    client = _client(cli, parent)
    if file_reader:
        _check_roles(client, dict.fromkeys(_EVIDENCE, _FILE_ROLE), pipeline=pipeline, restricted=True)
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
            # A valid synthetic inventory report one byte over the shared
            # budget isolates accounting from the report vocabulary check.
            larger = content.replace(b"400m", b"1000m")
            _require(len(larger) == len(content) + 1, "invalid_budget_fixture")
            try:
                ledger.reserve(caller, actor, larger)
            except ValueError as error:
                _require(str(error) == "budget_exhausted", "unexpected_budget_denial")
            else:
                raise auth.Blocked("cumulative_budget_not_enforced")
        rows[actor] = _publish(_client(cli, robot), ledger, caller, actor, content, directory)
        again = ChildHandles(db, **options).reserve(caller, actor, content)
        _require(again.pop("new") is False and again == rows[actor], "retry_changed_receipt")
    _require(ChildHandles(db, **options).usage() == _LIMIT, "wrong_usage")
    return rows


def _exercise(directory, cli, deployment, admin, writer, publisher, job, *, file_reader=False):
    project = publisher.project
    pipeline = job is not None
    for repo in _EVIDENCE:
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
        coexist._save(directory, "admission.json", _manifest(options, file_reader=file_reader))
        parent = robots["a1"]
        with ExitStack() as grants:
            for actor in _REPORTS:
                repo = "evidence-" + actor
                grants.enter_context(_repo_grant(cli, admin, robots[actor], repo, "repoWriter"))
                if file_reader:
                    grants.enter_context(_repo_grant(cli, admin, parent, repo, _FILE_ROLE))
                else:
                    grants.enter_context(native_pilot._grant(cli, admin, parent.principal,
                                                             dict(project=project, repo=repo)))
            for actor in _REPORTS:
                _check_roles(_client(cli, robots[actor]), {"evidence-" + actor: "repoWriter"},
                             pipeline=pipeline, restricted=file_reader)
            role = _FILE_ROLE if file_reader else "repoReader"
            _check_roles(_client(cli, parent), dict.fromkeys(_EVIDENCE, role),
                         pipeline=pipeline, restricted=file_reader)
            if file_reader:
                _check_publisher(writer, pipeline=pipeline)
            rows = _publish_reports(directory, options, cli, robots)
            ledger = ChildHandles(directory / "handles.db", **options)
            for actor, row in rows.items():
                sibling = "a6" if actor == "a4" else "a4"
                _expect_denied(PermissionError, ledger.resolve, _identity(robots[sibling], sibling),
                               sibling, row["handle_id"])
                _probe(cli, robots[sibling], row, permitted=False)
                _probe(cli, robots[actor], row, permitted=True)
                resolve(directory, options, cli, parent, row["handle_id"],
                        file_reader=file_reader, pipeline=pipeline)
                _probe(cli, parent, row, permitted=True)
            result = {} if job is None else job(directory, options, cli, parent, publisher, writer,
                                                rows, file_reader=file_reader)
        # Prove grant removal while all three sessions still authenticate.
        if file_reader:
            for robot in robots.values():
                _check_roles(_client(cli, robot), {}, pipeline=pipeline, restricted=True)
            result.update(parent_role=_FILE_ROLE, parent_permissions=sorted(_FILE_PERMISSIONS))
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


def run(root, project, *, job=None, file_reader=False):
    directory = root / project
    _require(type(file_reader) is bool, "invalid_reader_mode")
    _require(native_dispatch._TREE.fullmatch(project) and not os.path.lexists(directory),
             "fresh_project_required")
    cli, deployment, admin = native_pilot._admin(root)
    if file_reader:
        roles = auth._read(cli, "auth", "roles-for-permission", "REPO_READ", token=admin)
        _require(roles.splitlines().count(_FILE_ROLE) == 1, "file_reader_unavailable")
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
        data = _exercise(directory, cli, deployment, admin, writer, publisher, job, file_reader=file_reader)

    # Check final explicit bindings independently rather than inferring them
    # from successful mutation replies. Retain the project and audit commits.
    for repo in _EVIDENCE:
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
    parser.add_argument("--file-reader", action="store_true",
                        help="Require repoFileReader on both child reports for the parent")
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        report = run(args.runtime.resolve(strict=True), args.project, job=job, file_reader=args.file_reader)
    except auth.Blocked as exc:
        report = dict(status="blocked", reason=str(exc))
    except (Exception, KeyboardInterrupt):
        report = dict(status="blocked", reason="unverified_handles_or_cleanup")
    if args.file_reader and report["status"] == "blocked":
        report["requested_parent_role"] = _FILE_ROLE
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
