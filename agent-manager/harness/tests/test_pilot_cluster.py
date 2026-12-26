"""Run the pause preflight with a temporary runtime and only a fake kubectl."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from pach_harness.live_pach import _encode


SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "pilot-cluster.sh"
PROJECT = "pam-d-abcdef0123"
SECOND = "pam-d-456789abcd"
LEGACY = "replicationcontroller/pam-live-03-review-notes-v1"
FAKE = r"""#!/bin/sh
set -eu
[ "$1" = "--kubeconfig" ] && [ "$2" = "$ROOT/kube/config" ] || exit 10
[ "$3 $4 $5 $6" = "--context docker-desktop --namespace pam-e237-pilot" ] || exit 11
shift 6
printf '%s\n' "$*" >> "$ROOT/calls"
case "$1 $2" in
  "get deployment/pam-dex") printf '%s' local-oidc ;;
  "get deployment/pachd") printf '%s' "$RELEASE" ;;
  "get rc") [ "$3 $4" = "-o name" ]; printf '%s' "$NAMES" ;;
  "get replicationcontroller/"*)
    [ "$3 $4" = '-o jsonpath={.spec.replicas}{":"}{.status.replicas}' ] || exit 12
    printf '%s' "$COUNTS"
    exit "$COUNT_STATUS" ;;
  "scale "*|"rollout status"|"port-forward --address=127.0.0.1") ;;
  *) exit 13 ;;
esac
"""


def controller(project):
    return f"replicationcontroller/{project}-review-notes-v1"


def record(project):
    return _encode({"binding": {"project": project, "schema": 1},
                    "packet": {"project": project, "note": "private fixture"}})


class PilotClusterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = self.root / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        (tools / "kubectl").write_text(FAKE)
        (tools / "kubectl").chmod(0o700)

    def bind(self, project):
        path = self.root / project / "binding.json"
        path.parent.mkdir()
        path.write_bytes(record(project))
        return path

    def pause(self, *workers, counts="0:0", status="0", release="pam-e237-pilot", ok=False):
        log = self.root / "calls"
        log.write_text("")
        result = subprocess.run(
            ["/bin/sh", SCRIPT, self.root, "pause"], capture_output=True, text=True, timeout=10,
            env=dict(ROOT=str(self.root), PATH=str(self.root / "bin"), RELEASE=release,
                     NAMES="\n".join(workers), COUNTS=counts, COUNT_STATUS=status))
        calls = log.read_text().splitlines()
        self.assertTrue(calls)
        self.assertNotIn("private fixture", result.stdout + result.stderr)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(all(call.startswith("get ") for call in calls), calls)
        return calls

    def test_native_tree_requires_a_matching_marker_and_stopped_worker(self):
        project = "pam-tree-a000000000"
        worker = controller(project)
        marker = self.root / project / "native-tree.json"
        marker.parent.mkdir()
        self.pause(worker)
        marker.write_bytes(_encode(dict(schema=1, project=PROJECT)))
        self.pause(worker)
        marker.write_bytes(_encode(dict(schema=1, project=project)))
        self.pause(worker, counts="1:1")
        self.pause(worker, ok=True)

    def test_v2_requires_its_tree_marker_and_zero_replica_count(self):
        project = "pam-tree-a000000000"
        worker = controller(project).replace("-v1", "-v2")
        marker = self.root / project / "native-tree.json"
        marker.parent.mkdir()
        self.pause(worker)
        marker.write_bytes(_encode(dict(schema=1, project=PROJECT)))
        self.pause(worker)
        marker.write_bytes(_encode(dict(schema=1, project=project)))
        self.pause(worker.replace("-v2", "-v3"))
        self.pause(worker, counts="0:1")
        self.pause(worker, counts="1:0")
        calls = self.pause(controller(project), worker, ok=True)
        self.assertFalse(any(c.startswith("scale " + worker) for c in calls))

    def test_stopped_dispatches_are_checked_but_only_legacy_workers_are_scaled(self):
        self.bind(PROJECT)
        self.bind(SECOND)
        calls = self.pause(LEGACY, controller(PROJECT), controller(SECOND), ok=True)
        for project in (PROJECT, SECOND):
            self.assertEqual(sum(c.startswith("get " + controller(project) + " ") for c in calls), 1)
        self.assertEqual([c for c in calls if c.startswith("scale ")], [
            "scale deployment/pachd --replicas=0",
            f"scale {LEGACY} --replicas=0",
            "scale deployment/pg-bouncer --replicas=0",
            "scale statefulset/postgres statefulset/etcd --replicas=0",
        ])

    def test_desired_current_or_unconfirmed_replicas_block_the_entire_pause(self):
        self.bind(PROJECT)
        for counts in ("1:0", "0:1", "1:1", "0:", ":0", "", "0:0:0"):
            with self.subTest(counts=counts):
                self.pause(LEGACY, controller(PROJECT), counts=counts)
        self.pause(LEGACY, controller(PROJECT), status="1")

    def test_each_dispatch_requires_its_own_canonical_binding(self):
        self.bind(PROJECT)
        self.pause(controller(PROJECT), controller(SECOND))
        path = self.bind(SECOND)
        for raw in (b"invalid", b"[]", b"{}", record(PROJECT), record(SECOND) + b"\n",
                    _encode({"binding": {"project": SECOND}}),
                    _encode({"binding": {"project": SECOND}, "packet": {"project": PROJECT}})):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.pause(LEGACY, controller(SECOND))
        path.unlink()
        path.symlink_to(self.root / "copy")
        (self.root / "copy").write_bytes(record(SECOND))
        self.pause(controller(SECOND))

    def test_only_exact_demo_names_are_allowed_even_with_a_binding(self):
        for project in ("pam-d-abcdef012", "pam-d-abcdef01234", "pam-d-ABCDEF6543",
                        "pam-d-abcdef012z", "pam-live-04", "other"):
            self.bind(project)
            with self.subTest(project=project):
                self.pause(LEGACY, controller(project))
        self.bind(PROJECT)
        self.pause(controller(PROJECT), controller(PROJECT).replace("-v1", "-v2"))

    def test_authenticated_readback_only_needs_core_services(self):
        for action in ("resume", "forward-auth"):
            subprocess.run(["/bin/sh", SCRIPT, self.root, action], timeout=10, check=True,
                           env=dict(ROOT=str(self.root), RELEASE="pam-e237-pilot"))
        calls = (self.root / "calls").read_text().splitlines()
        self.assertIn("scale deployment/pachd --replicas=1", calls)
        self.assertFalse(any("review-notes" in cmd for cmd in calls))
        self.assertEqual(calls[-1], "port-forward --address=127.0.0.1 svc/pachd 30650:30650 30600:30600 30657:30657")

    def test_restart_provider_before_pachd(self):
        folder = self.root / "native/oidc"
        folder.mkdir(parents=True)
        (folder / "ca.crt").touch()
        for action in ("resume", "forward-oidc"):
            subprocess.run(["/bin/sh", SCRIPT, self.root, action], timeout=10, check=True,
                           env=dict(ROOT=str(self.root), RELEASE="pam-e237-pilot"))
        calls = (self.root / "calls").read_text().splitlines()
        self.assertLess(calls.index("scale deployment/pam-dex --replicas=1"),
                        calls.index("scale deployment/pachd --replicas=1"))
        self.assertEqual(calls[-1], "port-forward --address=127.0.0.1 svc/pam-dex 15556:5556")
        self.assertIn("scale deployment/pam-dex --replicas=0", self.pause(ok=True))

    def test_release_guard_precedes_controller_reads(self):
        self.assertEqual(len(self.pause(LEGACY, release="other")), 1)
