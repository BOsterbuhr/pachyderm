#!/bin/sh
# This local pilot owns one namespace on Docker Desktop. Call only between runs.
set -efu
root=$(cd "$1" && pwd -P)
action=$2
ns=pam-e237-pilot
pilotctl() {
  "$root/bin/kubectl" --kubeconfig "$root/kube/config" --context docker-desktop --namespace "$ns" "$@"
}
bound_worker() {
  # dispatch_demo.save writes one canonical object before publishing the packet.
  # Never print its contents or trust a path derived from an arbitrary RC.
  python3 -I -B -S - "$root" "$1" <<'PY'
import json
from pathlib import Path
import re
import sys

match = re.fullmatch(r"replicationcontroller/(pam-(?:d|tree)-[0-9a-f]{10})-review-notes-v([12])", sys.argv[2])
if not match:
    sys.exit(1)
project = match.group(1)
tree = project.startswith("pam-tree-")
if match.group(2) == "2" and not tree:
    sys.exit(1)
path = Path(sys.argv[1]) / project / ("native-tree.json" if tree else "binding.json")
try:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        sys.exit(1)
    raw = path.read_bytes()
    record = json.loads(raw)
    canonical = json.dumps(record, ensure_ascii=False, allow_nan=False,
                           sort_keys=True, separators=(",", ":")).encode()
    if tree:
        sys.exit(0 if raw == canonical and record == dict(project=project, schema=1) else 1)
    if (raw != canonical or not isinstance(record, dict) or set(record) != {"binding", "packet"}
            or not isinstance(record["binding"], dict) or record["binding"].get("project") != project
            or not isinstance(record["packet"], dict) or record["packet"].get("project", project) != project):
        sys.exit(1)
except (OSError, ValueError, RecursionError):
    sys.exit(1)
PY
}
release=$(pilotctl get deployment/pachd -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}')
[ "$release" = "$ns" ] || { echo "Unexpected Helm release" >&2; exit 1; }
dex_present() {
  [ -f "$root/native/oidc/ca.crt" ] || return 1
  labels=$(pilotctl get deployment/pam-dex -o 'jsonpath={.metadata.labels.pam}') || exit 1
  [ "$labels" = local-oidc ] || { echo "Unexpected provider identity" >&2; exit 1; }
}
case "$action" in
  pause)
    # Leave jobs, PVCs, Helm state and node storage in place. Reject unknown workers.
    controllers=$(pilotctl get rc -o name)
    to_scale=""
    for worker in $controllers; do
      case "$worker" in
        replicationcontroller/pam-live-0[123]-review-notes-v1|replicationcontroller/pam-proof02-review-notes-v1)
          to_scale="$to_scale $worker" ;;
        replicationcontroller/pam-d-*-review-notes-v1|replicationcontroller/pam-tree-*-review-notes-v[12])
          bound_worker "$worker" || { echo "Unrecognized dispatch. Inspect it before pausing." >&2; exit 1; }
          counts=$(pilotctl get "$worker" -o 'jsonpath={.spec.replicas}{":"}{.status.replicas}')
          [ "$counts" = "0:0" ] || { echo "Dispatch not confirmed stopped. Inspect it before pausing." >&2; exit 1; }
          ;;
        *) echo "Additional pipeline found. Inspect it before pausing." >&2; exit 1;;
      esac
    done
    pilotctl scale deployment/pachd --replicas=0
    pilotctl rollout status deployment/pachd --timeout=2m
    for worker in $to_scale; do
      pilotctl scale "$worker" --replicas=0
    done
    if dex_present; then
      pilotctl scale deployment/pam-dex --replicas=0
    fi
    pilotctl scale deployment/pg-bouncer --replicas=0
    pilotctl scale statefulset/postgres statefulset/etcd --replicas=0
    ;;
  resume)
    pilotctl scale statefulset/etcd statefulset/postgres --replicas=1
    for db in etcd postgres; do
      pilotctl rollout status "statefulset/$db" --timeout=3m
    done
    if dex_present; then
      pilotctl scale deployment/pam-dex --replicas=1
      pilotctl rollout status deployment/pam-dex --timeout=3m
    fi
    for service in pg-bouncer pachd; do
      pilotctl scale "deployment/$service" --replicas=1
      pilotctl rollout status "deployment/$service" --timeout=3m
    done
    # PPS owns worker lifecycles. Never wake a stopped pipeline to inspect its evidence.
    ;;
  forward)
    pilotctl port-forward --address=127.0.0.1 svc/pachd 30650:30650
    ;;
  forward-auth)
    pilotctl port-forward --address=127.0.0.1 svc/pachd 30650:30650 30600:30600 30657:30657
    ;;
  forward-oidc)
    dex_present || { echo "Missing local provider" >&2; exit 1; }
    pilotctl port-forward --address=127.0.0.1 svc/pam-dex 15556:5556
    ;;
  status)
    pilotctl get pods,pvc,rc
    ;;
  *) echo "Choose pause, resume, forward, forward-auth, forward-oidc or status" >&2; exit 2 ;;
esac
