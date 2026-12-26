"""Short-lived, project-scoped native sessions on the trusted pilot host."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import subprocess

from . import native_pilot as pilot
from .live_pach import RobotCredentials
from .pach_auth import _Parser, _read, _require, Blocked


def _remove_created_grants(cli, admin, principal, project):
    """Remove explicit creator bindings left behind by PFS after a synthetic run."""
    raw = _read(cli, "list", "repo", "--project", project, "--raw", token=admin).strip()
    found = []
    decoder = json.JSONDecoder()
    while raw:
        item, end = decoder.raw_decode(raw)
        raw = raw[end:].lstrip()
        ref = item["repo"]
        _require(ref["project"] == {"name": project} and ref["type"] == "user"
                 and ref["name"] in ("tasks", "review-notes"), "unexpected_project_repo")
        found.append(ref["name"])
    with ExitStack() as cleanup:
        for repo in found:
            acl = _read(cli, "auth", "get", "repo", repo, "--project", project, token=admin)
            if any(line.startswith(principal + ": ") for line in acl.splitlines()):
                cleanup.callback(_read, cli, "auth", "set", "repo", repo, "none", principal,
                                 "--project", project, token=admin)


@contextmanager
def session(root, project, *, provision=False, reports=False):
    """New projects get a writer. Existing ones get readers for the exact evidence set."""
    _require((project == "pam-live-03" and reports and not provision)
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
        else:
            repos = ["tasks", "review-notes"]
            if reports:
                repos.extend(["evidence-a1", "evidence-a4", "evidence-a6"])
            for repo in repos:
                cleanup.enter_context(pilot._grant(cli, admin, subject, dict(project=project, repo=repo)))
        yield RobotCredentials(project=project, deployment_id=deployment,
                               principal=subject, session_token=token)


def readback(root):
    from .pilot import TRANSFORM
    from .reconcile import Observer
    project = "pam-live-03"
    with session(root, project, reports=True) as credentials:
        client = Observer("grpc://127.0.0.1:30650", project=project, image=TRANSFORM,
                          node="desktop-worker", pachctl=root / "bin/pachctl", credentials=credentials)
        observed = client.reconcile(root / project)
        expected = Path(__file__).resolve().parents[2] / "evidence/readback.json"
        _require(observed == json.loads(expected.read_bytes()), "readback_changed")
    return dict(project=project, reports=len(observed["verified_reports"]),
                jobs=len(observed["verified_jobs"]), matched=True, session_revoked=True)


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--readback", action="store_true", required=True)
    options = parser.parse_args(argv)
    try:
        print(json.dumps(readback(options.runtime.resolve(strict=True))))
    except (Blocked, KeyError, ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("Native readback incomplete. Check grants and the original binding.") from None


if __name__ == "__main__":
    main()
