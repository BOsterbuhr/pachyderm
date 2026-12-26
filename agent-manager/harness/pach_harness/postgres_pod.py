"""Disposable PostgreSQL dispatch service on the isolated synthetic pilot only.

The database is private to this pod. Its disappearance ends the experiment.
Never retry an interrupted dispatch against a newly initialized pod.
"""
from pathlib import Path
import re
from time import monotonic, sleep

from .dispatch_demo import PilotCluster
from .dispatch_pach import SCOPE, TENANT
from .live_pach import _encode, _id, _json, _require

_POSTGRES = "docker.io/pachyderm/postgresql@sha256:1070cba5e0e7c752f0b6de6eedcc151f0b3106e0d8ab92053340c459c028a7f5"
_MIGRATIONS = ("000_database.sql", "001_manager.sql", "002_delivery.sql", "dispatch.sql")
_MODULES = ("postgres_config.py", "postgres_store.py", "postgres_dispatch.py")
_CONTROL = ("companion.py", "companion_server.py", "postgres_control.py", "run_control.py",
            "tree.py", "store.py", "manager.py", "native_identity.py")
_UID = "jsonpath={.metadata.uid}"

# Peer authentication uses the UID from the Unix socket and the passwd file
# in the database image. The dispatch UID cannot connect as bootstrap.
_BOOTSTRAP = r"""
set -euo pipefail
umask 077
export PATH=/usr/lib/postgresql/13/bin:$PATH PGDATA=/data/cluster PGHOST=/socket PGUSER=bootstrap
[[ $(id -un) == pgsql && $(id -un 65534) == nobody ]]
mkdir "$PGDATA"
initdb --locale=C -E UTF8 --auth-local=peer --auth-host=reject -U bootstrap >/dev/null
cat >"$PGDATA/pg_ident.conf" <<'MAP'
pam_owner pgsql bootstrap
pam_tenant nobody tenant_synthetic
MAP
cat >"$PGDATA/pg_hba.conf" <<'HBA'
local all bootstrap peer map=pam_owner
local pam_manager tenant_synthetic peer map=pam_tenant
local all all reject
HBA
postgres -k /socket -c unix_socket_permissions=0770 -c listen_addresses= \
    -c fsync=on -c synchronous_commit=on -c shared_buffers=16MB &
server=$!
trap 'kill -INT "$server" 2>/dev/null || true' EXIT
trap 'exit 1' TERM INT
for i in {1..60}; do
    kill -0 "$server"
    if pg_isready -q -d postgres; then break; fi
    sleep 1
done
psql -X -v ON_ERROR_STOP=1 -d postgres -f /migrations/000_database.sql >/dev/null
for file in 001_manager.sql 002_delivery.sql dispatch.sql; do
    psql -X -v ON_ERROR_STOP=1 -d pam_manager -f "/migrations/$file" >/dev/null
done
psql -X -v ON_ERROR_STOP=1 -d pam_manager >/dev/null <<'SQL'
BEGIN;
CREATE ROLE tenant_synthetic LOGIN IN ROLE pam_runtime;
INSERT INTO pam.tenants VALUES ('synthetic','tenant_synthetic'::regrole);
COMMIT;
SQL
if [[ -f /migrations/control.sql ]]; then
    psql -X -v ON_ERROR_STOP=1 -d pam_manager -f /migrations/control.sql >/dev/null
fi
touch /socket/ready
wait "$server"
"""

_START = """
left=180
until [ -f /socket/ready ] && [ -f /driver/ready ]; do
    [ "$left" -gt 0 ] || exit 1
    left=$((left - 1))
    sleep 1
done
exec python3 -B -S -m pach_harness.dispatch_server
"""


def _configure(spec, project, ledger_id):
    """Keep the standard dispatch TLS mount, service port and hardened pod defaults."""
    dispatch, = spec["containers"]
    dispatch["command"] = ["/bin/sh", "-ec", _START]
    dispatch["securityContext"]["runAsUser"] = 65534
    dispatch["env"] = [dict(name=name, value=value) for name, value in {
        "PYTHONPATH": "/driver", "PAM_IDENTITY_POLICY": "/etc/pam/policy.json",
        "PAM_DISPATCH_BACKEND": "postgres", "PAM_PG_SOCKET": "/socket",
        "PAM_PG_USER": "tenant_synthetic", "PAM_TENANT": TENANT, "PAM_PROJECT": project,
        "PAM_LEDGER_ID": ledger_id, "PAM_LEDGER_INIT": "1",
    }.items()]
    # The TLS directory belongs to the listener alone. Only the socket crosses
    # the container boundary, read-only on the dispatch side.
    dispatch["volumeMounts"] = [
        mount for mount in dispatch["volumeMounts"] if mount["name"] != "data"
    ] + [dict(name="socket", mountPath="/socket", readOnly=True),
         dict(name="policy", mountPath="/etc/pam", readOnly=True),
         dict(name="driver", mountPath="/driver")]
    spec["volumes"] = [v for v in spec["volumes"] if v["name"] != "data"] + [
        dict(name="data", emptyDir=dict(sizeLimit="256Mi")),
        # The pinned Bash stages heredocs on disk even for small peer maps.
        dict(name="pg-tmp", emptyDir=dict(medium="Memory", sizeLimit="8Mi")),
        dict(name="socket", emptyDir=dict(medium="Memory", sizeLimit="1Mi")),
        dict(name="driver", emptyDir=dict(sizeLimit="64Mi")),
        dict(name="policy", configMap=dict(name=project + "-policy")),
        dict(name="migrations", configMap=dict(name=project + "-migrations"))]
    spec["containers"].append(dict(
        name="postgres", image=_POSTGRES, command=["/bin/bash", "-c", _BOOTSTRAP],
        securityContext=dict(runAsUser=1000, readOnlyRootFilesystem=True,
                             allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])),
        resources=dict(requests=dict(cpu="50m", memory="64Mi"), limits=dict(memory="256Mi")),
        volumeMounts=[dict(name="socket", mountPath="/socket"),
                      dict(name="data", mountPath="/data"),
                      dict(name="pg-tmp", mountPath="/tmp"),
                      dict(name="migrations", mountPath="/migrations", readOnly=True)],
        readinessProbe={"exec": {"command": ["/usr/lib/postgresql/13/bin/pg_isready", "-q",
                                             "-h", "/socket", "-U", "bootstrap", "-d", "pam_manager"]},
                        "periodSeconds": 2, "timeoutSeconds": 3}))


class PostgresCluster(PilotCluster):
    """A fresh, single-project database for one synthetic native handoff."""

    def __init__(self, root, project):
        super().__init__(root, project)
        self.root = root

    def install(self, cleanup, directory, pins, *, ledger_id, policy, revision=None):
        _require(revision is None or isinstance(revision, str) and re.fullmatch("[0-9a-f]{64}", revision),
                 "Invalid control revision")
        self.revision = revision
        _require(not hasattr(self, "_ledger_id"), "Use a fresh pilot project")
        self._ledger_id = _id(ledger_id)
        _require(isinstance(policy, dict) and policy.get("schema") == 1
                 and isinstance(policy.get("principals"), list), "Missing dispatch policy")
        principals = policy["principals"]
        _require(all(isinstance(p, dict) and (p.get("tenant"), p.get("project")) ==
                     (TENANT, self.project) for p in principals), "Unexpected dispatch scope")
        for role in ("manager", "worker"):
            _require([p.get("sha256") for p in principals if p.get("role") == role] == [pins[role]],
                     "Expected a single pinned dispatch identity per role")
        migrations = Path(__file__).resolve().parents[2] / "core" / "migrations"
        self.create(cleanup, "ConfigMap", "-migrations", immutable=True,
                    data={name: (migrations / name).read_text("utf-8") for name in
                          _MIGRATIONS + (("control.sql",) if revision else ())})
        self.create(cleanup, "ConfigMap", "-policy", immutable=True,
                    data={"policy.json": _encode(policy).decode()})
        super().install(cleanup, directory, pins)
        _require(self._check_pod(), "Dispatch container no longer running")
        return self.pod_uid

    def create(self, cleanup, kind, suffix="", **fields):
        # Reuse the standard pinned Python image, service and worker secrets.
        _require(kind in {"Pod", "ConfigMap", "Service", "Secret"}, "Unexpected resource")
        if kind == "ConfigMap" and not suffix:
            fields["data"].update({name: Path(__file__).with_name(name).read_text("utf-8")
                                   for name in _MODULES + (_CONTROL if self.revision else ())})
        if kind == "Pod":
            _configure(fields["spec"], self.project, self._ledger_id)
            if self.revision:
                dispatch = fields["spec"]["containers"][0]
                dispatch["env"].append(dict(name="PAM_CONTROL_REVISION", value=self.revision))
        name = self.project + suffix
        metadata = dict(name=name, labels={"pam": self.project})
        resource = dict(apiVersion="v1", kind=kind, metadata=metadata, **fields)
        uid = self.call("create", "-f", "-", "-o", _UID, data=_encode(resource)).decode()
        _require(uid, "Creation outcome unknown")
        cleanup.callback(self.remove, kind.lower() + "/" + name, uid)
        if kind == "Pod":
            from .postgres_config import deliver_driver
            self.pod_uid = uid
            deadline = monotonic() + 90
            while not self._check_pod():
                _require(monotonic() < deadline, "Dispatch container failed to start")
                sleep(1)
            deliver_driver(self, self.root)

    def _check_pod(self):
        pod = _json(self.call("get", "pod/" + self.project, "-o", "json"))
        _require(pod["metadata"]["uid"] == self.pod_uid and not pod["metadata"].get("deletionTimestamp"),
                 "Dispatch pod identity changed")
        statuses = pod.get("status", {}).get("containerStatuses", [])
        _require(not any("terminated" in c["state"] for c in statuses), "Dispatch pod stopped")
        return any(c["name"] == "dispatch" and "running" in c["state"] for c in statuses)

    def remove(self, target, uid):
        current = self.call("get", target, "--ignore-not-found", "-o", _UID).decode()
        if not current:
            return
        _require(current == uid, "Dispatch resource identity changed")
        kind, name = target.split("/")
        uri = f"/api/v1/namespaces/{SCOPE}/{kind}s/{name}"
        options = dict(apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=uid))
        self.call("delete", "--raw", uri, "-f", "-", data=_encode(options))
        self.call("wait", "--for=delete", target, "--timeout=60s")
