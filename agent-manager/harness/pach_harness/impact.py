"""Offline revision lookup over a host-admitted inventory of signed pilot trees."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .archive import _COMMIT, _encode, verify_archive
from .native_identity import Principal, _LABEL, _mapping


@dataclass(frozen=True)
class Admission:
    """The host pins this binding independently. The v1 archive lacks tenant and owner."""

    tenant: str
    project: str
    owner: str
    snapshot_sha256: str
    directory: Path
    trusted_key: Path


@dataclass(frozen=True)
class Revision:
    repo_type: str
    repo: str
    commit: str
    path: str = ""

    def key(self):
        if (not all(type(v) is str for v in (self.repo_type, self.repo, self.commit, self.path))
                or not _COMMIT.fullmatch(self.commit) or not _LABEL.fullmatch(self.repo)
                or (self.repo_type, self.path) not in {
                    ("spec", ""), ("user", "/report.md"), ("user", "/task.json")}):
            raise ValueError("Invalid pilot revision")
        return self.repo_type, self.repo, self.commit, self.path


def _edges(tree):
    """Only explicit PPS references connect files. Delegation alone implies no file use."""
    parents = {a["id"]: a.get("parent_id") for a in tree["agents"]}
    files = {f["commit"]: {k: f[k] for k in ("repo", "commit", "path", "digest")}
             for f in tree["artifacts"]}
    linked = set()
    for job in tree["jobs"]:
        source, output = files[job["source_commit"]], files[job["output_commit"]]
        aid = job["agent_id"]
        record = dict(agent_id=aid, parent_id=parents[aid], job_id=job["id"],
                      pipeline=job["pipeline"], version=job["pipeline_version"],
                      spec_commit=job["spec_commit"], input_commit=job["input_commit"],
                      source=source, output=output)
        yield Revision("spec", job["pipeline"], job["spec_commit"]), record
        for ref in (source, output):
            linked.add(ref["commit"])
            yield Revision("user", ref["repo"], ref["commit"], ref["path"]), record
    for f in tree["artifacts"]:
        if f["commit"] not in linked:
            aid = f["agent_id"]
            yield (Revision("user", f["repo"], f["commit"], f["path"]),
                   dict(agent_id=aid, parent_id=parents[aid], file=files[f["commit"]]))


class ImpactIndex:
    """Single-process, disposable projection. Expose only lookup and withdraw to callers.

    The host's authenticate(credential) verifies the session and returns a Principal.
    Recheck the operator's current mapping for every operation, including retries.
    """

    def __init__(self, admissions, *, authenticate, policy_path):
        self._inventory = tuple(admissions)
        self._authenticate = authenticate
        self._policy = Path(policy_path).absolute()
        self._withdrawn = set()
        self._db = None
        self.rebuild()

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    def rebuild(self):
        """Reverify the entire inventory. Refuse stale or partial results on failure."""
        self.close()
        db = sqlite3.connect(":memory:")
        try:
            db.executescript("""
                CREATE TABLE cases (
                    tenant TEXT, project TEXT, run_id TEXT, owner TEXT, digest TEXT UNIQUE,
                    PRIMARY KEY (tenant, project, run_id)
                );
                CREATE TABLE hits (
                    tenant TEXT, project TEXT, run_id TEXT, repo_type TEXT, repo TEXT,
                    revision TEXT, path TEXT, resource TEXT
                );
                CREATE INDEX revision_lookup ON hits (tenant, project, repo_type, repo, revision, path);
            """)
            pinned = {}
            for case in self._inventory:
                if not all(type(v) is str and _LABEL.fullmatch(v)
                           for v in (case.tenant, case.project, case.owner)):
                    raise ValueError("Invalid admission")
                report = verify_archive(case.directory, trusted_key=case.trusted_key)
                tree = report["snapshot"]
                if (report["integrity"] != "verified" or report["completeness"] != "complete"
                        or tree.get("project") != case.project
                        or sha256(_encode(tree)).hexdigest() != case.snapshot_sha256):
                    raise ValueError("Unverified, incomplete or mismatched pilot")
                # Signed cases can still disagree about a shared immutable reference.
                for f in tree["artifacts"]:
                    key = (case.tenant, case.project, f["repo"], f["commit"], f["path"])
                    if pinned.setdefault(key, f["digest"]) != f["digest"]:
                        raise ValueError("Conflicting file digests")
                for job in tree["jobs"]:
                    key = (case.tenant, case.project, job["pipeline"], job["spec_commit"])
                    spec = (job["pipeline_version"], job["image"])
                    if pinned.setdefault(key, spec) != spec:
                        raise ValueError("Conflicting pipeline revisions")
                identity = (case.tenant, case.project, tree["run_id"])
                db.execute("INSERT INTO cases VALUES (?,?,?,?,?)",
                           (*identity, case.owner, case.snapshot_sha256))
                db.executemany("INSERT INTO hits VALUES (?,?,?,?,?,?,?,?)",
                               ((*identity, *rev.key(), _encode(record).decode())
                                for rev, record in _edges(tree)))
            db.commit()
            db.execute("PRAGMA query_only=ON")
        except Exception:
            db.close()
            raise
        self._db = db

    def lookup(self, credential, revision):
        return self._report(credential, revision, "observer")

    def withdraw(self, credential, revision):
        """Mark a matching revision locally and return owner queues. Never send them."""
        return self._report(credential, revision, "manager")

    def _report(self, credential, revision, role):
        try:
            actor = self._authenticate(credential)
            if (type(actor) is not Principal or actor.role != role
                    or actor != _mapping(self._policy, actor.subject)):
                raise PermissionError
        except Exception:
            raise PermissionError("impact_denied") from None
        if self._db is None:
            raise RuntimeError("Impact index unavailable")
        if type(revision) is not Revision:
            raise ValueError("Expected a pilot revision")
        key = (actor.tenant, actor.project, *revision.key())
        routes = {}
        for owner, run, digest, resource in self._db.execute("""
            SELECT owner, run_id, digest, resource FROM hits
            JOIN cases USING (tenant, project, run_id)
            WHERE tenant=? AND project=? AND repo_type=? AND repo=? AND revision=? AND path=?
            ORDER BY owner, run_id, resource
        """, key):
            routes.setdefault(owner, []).append(dict(run_id=run, snapshot_sha256=digest,
                                                     **json.loads(resource)))
        if role == "manager" and routes:
            self._withdrawn.add(key)
        return dict(tenant=actor.tenant, project=actor.project, revision=asdict(revision),
                    withdrawn_locally=key in self._withdrawn, routes=routes)
