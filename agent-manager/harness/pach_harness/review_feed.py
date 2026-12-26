"""Host-side observer reads for explicitly scoped AgentTree checkpoints.

The trusted host selects the store, operator policy and authentication adapter.
It admits runs with create_review_tree. Never accept these settings, a subject
string or a Principal from a request. Expose only read methods to observers.
"""

from contextlib import closing
from pathlib import Path
import sqlite3

from .archive import _check_agents, _public
from .console import render
from .models import parse_json
from .native_identity import Principal, _LABEL, _mapping
from .store import _APP_ID
from .tree import AgentTree, MAX_TURNS


def _scope(tenant, project):
    if not all(type(v) is str and _LABEL.fullmatch(v) for v in (tenant, project)):
        raise ValueError("Invalid review scope")
    return dict(tenant=tenant, project=project)


def create_review_tree(store, goal, key, *, tenant, project, profile="fixture", budget=MAX_TURNS):
    """Trusted admission only. Store.create pins scope in the write-once run spec."""
    pinned = dict(review_scope=_scope(tenant, project), source=profile)
    return AgentTree.create(store, goal, key, profile=pinned, budget=budget)


def _snapshot(db, run_id, spec, scope):
    # Recheck the authorized spec inside the same read transaction as the events.
    db.execute("BEGIN")
    version, raw = db.execute("SELECT version,state FROM runs WHERE run_id=? AND spec=?",
                              (run_id, spec)).fetchone()
    state = parse_json(raw)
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
    """

    def __init__(self, checkpoints, policy_path, authenticate):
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
                scope = _scope(**parse_json(spec)["profile"]["review_scope"])
                actor = self._authenticate(credential, role="observer", **scope)
                if (type(actor) is not Principal or actor.role != "observer"
                        or actor.tenant != scope["tenant"] or actor.project != scope["project"]
                        or actor != _mapping(self._policy, actor.subject)):
                    raise PermissionError
                view = _snapshot(db, run_id, spec, scope)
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
        return render(view, observer=True)
