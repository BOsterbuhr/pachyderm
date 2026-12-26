"""Exercise the two local reviewers against verified sessions and pinned PFS receipts."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import local_login, local_provider, native_access, pach_auth
from .live_pach import _encode
from .native_identity import Principal, _mapping, _Revoked
from .native_pilot import _admin, _private
from .pach_auth import _read, _require
from .recovery_demo import _case
from .review_feed import ReviewFeed, create_review_tree
from .store import Store
from .tree_fixture import GOAL, TreeFixture


# Operator-selected synthetic projects. Never use a requested project to pick an identity.
SCOPES = {
    "reviewer": ("synthetic", "pam-d-81ee394d61"),
    "peer": ("peer", "pam-d-336da8d4ef"),
}


class NativeReviewer:
    """Authenticate a session through live WhoAmI, then verify grants before every read."""

    def __init__(self, cli, cluster_pin, policy_path, *, host_step=False):
        _require(type(host_step) is bool, "invalid_profile")
        self.host_step = host_step
        self.cli = cli
        self.pin = cluster_pin
        self.policy = policy_path

    def __call__(self, token, *, tenant, project, role):
        _require(type(token) is str and re.fullmatch(r"[a-f0-9]{32}", token)
                 and role == "observer", "invalid_session")
        local_login._cluster(self.cli, self.pin)
        session = _read(self.cli, "auth", "whoami", token=token)
        match = re.fullmatch(r'You are "(user:[^"\n]+)"\nsession expires: (.+)\n', session)
        _require(match, "wrong_session")
        expiry = datetime.strptime(match[2], "%d %b %y %H:%M UTC").replace(tzinfo=timezone.utc)
        _require(expiry > datetime.now(timezone.utc), "expired_session")
        # The subject here is the verified Pachyderm user, not a client-supplied email.
        subject = match[1]
        principal = _mapping(self.policy, subject)
        _require((principal.tenant, principal.project, principal.role, principal.principal)
                 == (tenant, project, role, subject), "scope_denied")
        if self.host_step:
            _require(tenant == "synthetic", "scope_denied")
            _grants(self.cli, token, project, own=True, host_step=True)
        else:
            _grants(self.cli, token, project, own=True)
        return principal


def _host_repos(cli, token, project, repos):
    """pachctl emits one JSON object per repo, including its project and type."""
    raw = _read(cli, "list", "repo", "--project", project, "--raw", token=token).strip()
    decoder = json.JSONDecoder(object_pairs_hook=pach_auth._unique)
    remaining = set(repos)
    while raw:
        item, end = decoder.raw_decode(raw)
        ref = item.get("repo") if isinstance(item, dict) else None
        name = ref.get("name") if isinstance(ref, dict) else None
        _require(isinstance(name, str) and name in remaining
                 and ref == dict(name=name, type="user", project=dict(name=project)), "repo_mismatch")
        remaining.remove(name)
        raw = raw[end:].lstrip()
    _require(not remaining, "repo_mismatch")


def _grants(cli, token, project, *, own, host_step=False):
    if host_step:
        _require(own and re.fullmatch("pam-tree-[0-9a-f]{10}", project), "scope_denied")
    ref = dict(name=project)
    info = pach_auth._object(_read(cli, "inspect", "project", project, "--raw", token=token))
    _require(info.get("project") == ref, "project_mismatch")
    pach_auth._permissions(info, "projectViewer" if own else None, {"PROJECT_LIST_REPO"} if own else set())
    # A tree reviewer gets only projectViewer and may see the redacted feed.
    # The two separate file-test accounts need repoReader on dispatch receipts.
    tree = project.startswith("pam-tree-")
    repos = ["review-notes", "tasks"]
    if host_step:
        repos.append("evidence-a1")
        _host_repos(cli, token, project, repos)
    elif tree:
        repos.extend(["evidence-a1", "evidence-a4", "evidence-a6"])
    for repo in repos:
        info = pach_auth._object(_read(cli, "inspect", "repo", repo, "--project", project,
                                       "--raw", token=token))
        _require(info.get("repo") == dict(project=ref, name=repo, type="user"), "repo_mismatch")
        readable = own and not tree
        pach_auth._permissions(info, "repoReader" if readable else None,
                               pach_auth._READER if readable else set())


def _receipt(root, project):
    _, _, proof = _case(root / project)
    return dict(project=project, repo="review-notes", path="/receipt.json",
                commit=proof["output_commit"], sha256=proof["sha256"])


def _denied(db, policy, authenticate, run, token, reason):
    # The public feed deliberately hides authentication and storage failures.
    # Count only a decision observed inside this specific read as denial evidence.
    observed = []

    def trace(credential, **scope):
        try:
            return authenticate(credential, **scope)
        except _Revoked:
            observed.append("revoked")
            raise
        except pach_auth.Blocked as exc:
            if exc.args == ("scope_denied",):
                observed.append("foreign")
            raise

    try:
        ReviewFeed(db, policy, trace).read(run, token)
    except PermissionError:
        _require(observed == [reason], "review_denial_unconfirmed")
        return
    raise ValueError("Unexpected access")


def _check_receipt(cli, token, user, target, own):
    expected = "verified" if own else "forbidden"
    _require(native_access._s3(None, user, target) == "anonymous_rejected",
             "anonymous_s3_unconfirmed")
    _require(native_access._pfs(cli, token, user, target, own) == expected
             and native_access._s3(token, user, target) == expected, "read_matrix_mismatch")


def exercise(root):
    cli, deployment, admin = _admin(root)
    configured = pach_auth._object(_read(cli, "auth", "get-config", token=admin))
    _require(configured.get("issuer") == local_provider.ISSUER
             and configured.get("client_id") == "pam-pachd"
             and configured.get("redirect_uri") == local_provider.CALLBACK
             and configured.get("user_accessible_issuer_host") == local_provider.LOCAL
             and configured.get("require_email_verified") is True
             and not configured.get("localhost_issuer"), "issuer_config_mismatch")
    del configured, admin
    pin = _private(root / "native/cluster.json")
    records = []
    with tempfile.TemporaryDirectory(dir=root / "native") as tmp:
        db, policy = Path(tmp) / "runs.sqlite", Path(tmp) / "readers.json"
        principals, runs = [], {}
        with closing(Store(db)) as store:
            for name, (tenant, project) in SCOPES.items():
                user = "user:" + name + "@pam.local"
                principals.append(asdict(Principal(user, tenant, project, "observer", user)))
                tree = create_review_tree(store, GOAL, name, tenant=tenant, project=project)
                tree.run(TreeFixture())
                runs[project] = tree.run_id
        authenticate = NativeReviewer(cli, pin, policy)
        feed = ReviewFeed(db, policy, authenticate)
        for name, (tenant, project) in SCOPES.items():
            policy.write_bytes(_encode(dict(schema=1, principals=principals, revoked=[])))
            email = name + "@pam.local"
            user = "user:" + email
            token = local_login._session(cli, deployment, root / "native" / (name + "-session.json"), email)
            view = feed.read(runs[project], token)
            cursor = view["version"]
            _require(cursor > 1 and feed.read(runs[project], token, after=cursor)["events"] == [],
                     "review_cursor_failed")
            html = feed.console(runs[project], token, expected_version=cursor)
            _require(html and token not in html, "unsafe_view")
            foreign, = (p for p in runs if p != project)
            _grants(cli, token, foreign, own=False)
            _denied(db, policy, authenticate, runs[foreign], token, "foreign")
            for pr in (project, foreign):
                _check_receipt(cli, token, user, _receipt(root, pr), pr == project)
            policy.write_bytes(_encode(dict(schema=1, principals=principals, revoked=[user])))
            _denied(db, policy, authenticate, runs[project], token, "revoked")
            records.append(dict(reviewer=name, project=project, tenant=tenant,
                                own_receipt=["pfs", "s3"], foreign_denied=["pfs", "s3", "tree"],
                                policy_revocation_denied=True, fixture_events=cursor))
    return dict(schema=1, issuer=local_provider.ISSUER, client="pam-pachd", verified_email_required=True,
                checks=records, scope="native sessions, live receipts, synthetic review trees",
                foreign_metadata_visible=True, external_actions_enabled=False)


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = exercise(args.runtime.resolve(strict=True))
    except pach_auth.Blocked as exc:
        raise SystemExit(f"Review blocked ({exc})") from None
    except (TypeError, ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("Review blocked. Check the two local sessions and trusted pilot.") from None
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
