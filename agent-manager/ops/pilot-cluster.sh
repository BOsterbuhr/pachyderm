#!/bin/sh
# This local pilot owns one namespace on Docker Desktop. Call only between runs.
set -eu
root=$(cd "$1" && pwd -P)
action=$2
ns=pam-e237-pilot
pilotctl() {
  "$root/bin/kubectl" --kubeconfig "$root/kube/config" --context docker-desktop --namespace "$ns" "$@"
}
release=$(pilotctl get deployment/pachd -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}')
[ "$release" = "$ns" ] || { echo "Unexpected Helm release" >&2; exit 1; }
case "$action" in
  pause)
    # Leave jobs, PVCs, Helm state and node storage in place. Reject unknown workers.
    controllers=$(pilotctl get rc -o name)
    for worker in $controllers; do
      case "$worker" in
        replicationcontroller/pam-live-0[123]-review-notes-v1|replicationcontroller/pam-proof02-review-notes-v1) ;;
        *) echo "Additional pipeline found. Inspect it before pausing." >&2; exit 1;;
      esac
    done
    pilotctl scale deployment/pachd --replicas=0
    pilotctl rollout status deployment/pachd --timeout=2m
    for worker in $controllers; do
      pilotctl scale "$worker" --replicas=0
    done
    pilotctl scale deployment/pg-bouncer --replicas=0
    pilotctl scale statefulset/postgres statefulset/etcd --replicas=0
    ;;
  resume)
    pilotctl scale statefulset/etcd statefulset/postgres --replicas=1
    for db in etcd postgres; do
      pilotctl rollout status "statefulset/$db" --timeout=3m
    done
    for service in pg-bouncer pachd; do
      pilotctl scale "deployment/$service" --replicas=1
      pilotctl rollout status "deployment/$service" --timeout=3m
    done
    if pilotctl get rc/pam-live-03-review-notes-v1 --ignore-not-found -o name | grep -q 'pam-live-03'; then
      pilotctl scale rc/pam-live-03-review-notes-v1 --replicas=1
    fi
    ;;
  forward)
    pilotctl port-forward --address=127.0.0.1 svc/pachd 30650:30650
    ;;
  status)
    pilotctl get pods,pvc,rc
    ;;
  *) echo "Choose pause, resume, forward or status" >&2; exit 2 ;;
esac
