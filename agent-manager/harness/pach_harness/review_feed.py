"""Host-side observer reads for explicitly scoped AgentTree checkpoints.

The trusted host selects the store, operator policy and authentication adapter.
It admits runs with create_review_tree. Never accept these settings, a subject
string or a Principal from a request. Expose only read methods to observers.
"""

import argparse
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .archive import _check_agents, _public, _review
from .console import render
from .models import parse_json
from .native_identity import Principal, _LABEL, _mapping
from .store import Store, _APP_ID
from .tree import AgentTree, MAX_TURNS


# Independent pins for the reviewed HostTree build. Never read these from the case.
_HOST_IMAGE = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
_HOST_TRANSFORM = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"


def _scope(tenant, project):
    if not all(type(v) is str and _LABEL.fullmatch(v) for v in (tenant, project)):
        raise ValueError("Invalid review scope")
    return dict(tenant=tenant, project=project)


def create_review_tree(store, goal, key, *, tenant, project, profile="fixture", budget=MAX_TURNS):
    """Trusted admission only. Store.create pins scope in the write-once run spec."""
    pinned = dict(review_scope=_scope(tenant, project), source=profile)
    return AgentTree.create(store, goal, key, profile=pinned, budget=budget)


def _check_host_tree(state, run_id):
    # The host-step observer checks only three native repos. Do not extend that
    # permission check to other report writers or partial checkpoints.
    tree = _public(dict(state, run_id=run_id))
    if (len(tree["agents"]) != 2 or len(tree["jobs"]) != 1 or len(tree["artifacts"]) != 2
            or {f["repo"] for f in tree["artifacts"]} != {"evidence-a1", "review-notes"}
            or tree["jobs"][0]["image"] != _HOST_TRANSFORM
            or any(r["image"] != _HOST_IMAGE for r in tree["sandbox_receipts"])
            or _review(tree)["gaps"]):
        raise ValueError("Unexpected host review")


def _snapshot(db, run_id, spec, scope, *, pilot_project, host_step):
    # Recheck the authorized spec inside the same read transaction as the events.
    db.execute("BEGIN")
    version, raw = db.execute("SELECT version,state FROM runs WHERE run_id=? AND spec=?",
                              (run_id, spec)).fetchone()
    state = parse_json(raw)
    if pilot_project is not None and (state.get("mode") != "live-pilot"
                                      or state.get("project") != pilot_project):
        raise ValueError("Unexpected pilot checkpoint")
    rows = db.execute("SELECT seq,at,payload FROM events WHERE run_id=? ORDER BY seq", (run_id,))
    events = [dict(parse_json(payload), seq=seq, at=at) for seq, at, payload in rows]
    if len(events) != version or any(e["seq"] != i for i, e in enumerate(events, 1)):
        raise ValueError("Incomplete event history")

    # The archive projection already limits public fields and rejects sensitive
    # text. Observer access additionally excludes file bodies and runtime details.
    state["events"] = events
    for table in ("agents", "events", "jobs", "artifacts", "sandbox_receipts"):
        for row in state.get(table, []):
            if any(row.get(k, v) != v for k, v in scope.items()):
                raise ValueError("Foreign record")
            if state["mode"] != "simulation" and table in ("jobs", "artifacts") and not row.get("project"):
                raise ValueError("Unscoped record")
    if any(state.get(k, v) != v for k, v in scope.items()):
        raise ValueError("Foreign checkpoint")
    if host_step:
        _check_host_tree(state, run_id)
    for artifact in state["artifacts"]:
        artifact.pop("content", None)
    for job in state["jobs"]:
        job.pop("image", None)
    state["sandbox_receipts"] = [
        {k: row.get(k) for k in ("seq", "agent_id", "sandbox_id", "deleted")}
        for row in state.get("sandbox_receipts", [])
    ]
    public = _public(dict(state, run_id=run_id))
    agents = _check_agents(public, [])
    for table in ("events", "jobs", "artifacts", "sandbox_receipts"):
        if any(row.get("agent_id") not in agents for row in public.get(table, [])):
            raise ValueError("Unknown record owner")
    return dict(public, version=version, **scope)


class ReviewFeed:
    """One host-owned feed, with a fresh identity and policy check per read.

    authenticate(credential, *, tenant, project, role) must verify the credential
    and return a native_identity.Principal. For OIDC, call NativeIdentity.authorize
    with the same scope and an independently authenticated WhoAmI principal.

    An operator-pinned pilot_project selects only that synthetic PilotTree.
    Set host_step on both the feed and the native reviewer for the two-agent case.
    The reader never accepts a project override from an observer.
    """

    def __init__(self, checkpoints, policy_path, authenticate, *, pilot_project=None, host_step=False):
        if pilot_project is not None and (type(pilot_project) is not str
                                          or not re.fullmatch("pam-tree-[a-f0-9]{10}", pilot_project)):
            raise ValueError("Invalid native pilot project")
        self._pilot_project = pilot_project
        if type(host_step) is not bool or (host_step and pilot_project is None):
            raise ValueError("Expected a pinned host project")
        self._host_step = host_step
        self._uri = Path(checkpoints).absolute().as_uri() + "?mode=ro"
        self._policy = Path(policy_path).absolute()
        self._authenticate = authenticate

    def read(self, run_id, credential, *, after=0, expected_version=None):
        """Refresh the full tree and append events after this run's last version.

        Resume with the previous response's version as after. Set expected_version
        only for a read pinned to an exact revision. Discard any local view on denial.
        """
        try:
            with closing(sqlite3.connect(self._uri, uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                if db.execute("PRAGMA application_id").fetchone()[0] != _APP_ID:
                    raise ValueError("Wrong database")
                spec, = db.execute("SELECT spec FROM runs WHERE run_id=?", (run_id,)).fetchone()
                profile = parse_json(spec)["profile"]
                if self._pilot_project is None:
                    scope = _scope(**profile["review_scope"])
                elif self._host_step:
                    expected = dict(host_step=1, project=self._pilot_project, image=_HOST_IMAGE,
                                    transform=_HOST_TRANSFORM)
                    if profile != expected or type(profile["host_step"]) is not int:
                        raise PermissionError
                    scope = _scope("synthetic", self._pilot_project)
                elif profile == {"pilot": self._pilot_project}:
                    scope = _scope("synthetic", self._pilot_project)
                else:
                    raise PermissionError
                actor = self._authenticate(credential, role="observer", **scope)
                if (type(actor) is not Principal or actor.role != "observer"
                        or actor.tenant != scope["tenant"] or actor.project != scope["project"]
                        or actor != _mapping(self._policy, actor.subject)):
                    raise PermissionError
                view = _snapshot(db, run_id, spec, scope, pilot_project=self._pilot_project,
                                 host_step=self._host_step)
        except Exception:
            # Fail closed for expired credentials, revoked grants, corrupt records
            # or unavailable stores. Never echo token, policy or checkpoint data.
            raise PermissionError("review_denied") from None

        # Check the cursor only after authorization, even on unchanged polls.
        version = view["version"]
        if (type(after) is not int or not 0 <= after <= version
                or (expected_version is not None
                    and (type(expected_version) is not int or expected_version != version))):
            raise ValueError("review_version_mismatch")
        view["events"] = view["events"][after:]
        if "sandbox_receipts" in view:
            view["sandbox_receipts"] = [r for r in view["sandbox_receipts"]
                                        if type(r.get("seq")) is int and after < r["seq"] <= version]
        return view

    def console(self, run_id, credential, *, expected_version=None):
        """Export a full offline copy. Later revocation blocks only new requests."""
        view = self.read(run_id, credential, expected_version=expected_version)
        html = render(view, observer=True)
        if self._host_step:
            # Only the static banner changes. The CSP-protected script and
            # escaped snapshot stay intact, including any user-provided text.
            html = html.replace("<strong>Scripted model · real Pachyderm and OpenShell</strong>",
                                "<strong>Host-selected proposals · real Pachyderm and OpenShell</strong>", 1)
        return html


def _demo(root, after, console):
    """One synthetic run and one in-process session, isolated from any real store."""
    from .tree_fixture import GOAL, TreeFixture

    actor = Principal("demo-observer", "synthetic", "pam-demo", "observer", "robot:demo")
    policy, db = root / "policy.json", root / "demo.sqlite"
    policy.write_text(json.dumps(dict(schema=1, principals=[asdict(actor)], revoked=[])))
    with closing(Store(db)) as store:
        tree = create_review_tree(store, GOAL, "demo", tenant=actor.tenant, project=actor.project)
        tree.run(TreeFixture())

    session = object()

    def authenticate(credential, *, tenant, project, role):
        if credential is not session or (tenant, project, role) != (actor.tenant, actor.project, actor.role):
            raise PermissionError
        return actor

    feed = ReviewFeed(db, policy, authenticate)
    view = feed.read(tree.run_id, session, after=after)
    if console:
        html = feed.console(tree.run_id, session, expected_version=view["version"])
        with console.open("x", encoding="utf-8") as stream:
            stream.write(html)
    return view


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Inspect a new synthetic run with a simulated observer. No live login or cluster.",
        allow_abbrev=False)
    parser.add_argument("--demo", action="store_true", required=True, help="Run the offline example")
    parser.add_argument("--after", type=int, default=0, help="Show events after this example version")
    parser.add_argument("--console", type=Path, help="Save the complete read-only tree to a new HTML file")
    args = parser.parse_args(argv)
    try:
        with TemporaryDirectory() as directory:
            view = _demo(Path(directory), args.after, args.console)
    except FileExistsError:
        print("Choose a new output path for the Console.", file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error):
        print("Review unavailable. Check the event version and output path.", file=sys.stderr)
        return 2
    print(json.dumps(view, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
