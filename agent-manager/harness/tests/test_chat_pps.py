"""Synthetic CLI responses for native chat publication. No live resources."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from pach_harness.chat_pps import ChatPPS, PipelineError, _spec


CID, TID, REV, COMMIT = (v * 32 for v in "abcd")
PROJECT = {"name": "pam-chat"}
REPO, PIPELINE = "in-" + CID[:16], "run-" + CID[:16]
PIPE = dict(name=PIPELINE, project=PROJECT)
PAYLOAD = b'{"answer":"content never executed as a command"}'


def raw(data):
    return json.dumps(data).encode()


def ref(name, commit=COMMIT, kind="user"):
    return dict(id=commit, repo=dict(name=name, type=kind, project=PROJECT))


def listing(cid=CID):
    def row(name):
        return raw(dict(repo=ref(name)["repo"], auth_info=dict(roles=["repoOwner"]),
                        description="Harness conversation " + cid))
    return row(REPO) + b"\n" + row(PIPELINE) + b"\n"


def previous(tid=TID, rev=REV):
    return raw(dict(commit=ref(REPO), description=f"Harness turn {tid} {rev}", finished="done"))


def revision():
    return dict(pipeline=PIPE, spec_commit=ref(PIPELINE, REV, "spec"), type="PIPELINE_TYPE_TRANSFORM",
                version="1", effective_spec_json=json.dumps(_spec(CID)))


def verified():
    source = dict(commit=ref(REPO), finished="done")
    result = dict(commit=ref(PIPELINE), finished="done",
                  direct_provenance=[ref(PIPELINE, REV, "spec"), ref(REPO)])
    pfs = dict(name="turns", repo=REPO, project="pam-chat", repo_type="user", glob="/turn.json",
               branch="master", commit=COMMIT)
    job = dict(job=dict(id=COMMIT, pipeline=PIPE), details=dict(input=dict(pfs=pfs)),
               state="JOB_SUCCESS", pipeline_version="1", finished="done",
               data_processed="1", data_total="1", output_commit=ref(PIPELINE))
    return [raw(source), PAYLOAD, raw(job), raw(result), PAYLOAD,
            sha256(PAYLOAD).hexdigest().encode() + b"  turn.json\n", raw(revision())]


class ChatPPSTests(unittest.TestCase):
    def setUp(self):
        self.client = ChatPPS(Path("/bin/pachctl"), Path("/private/config"))
        self.events = []
        self.publish = lambda: self.client.publish(CID, TID, PAYLOAD, lambda *e: self.events.append(e))

    def test_initial_creation_pinned_transform_and_verified_receipt(self):
        replies = [b"", b"", raw(_spec(CID)), b"", raw(revision()), b"",
                   COMMIT.encode() + b"\n", b"", b"", *verified()]
        with patch.object(self.client, "_call", side_effect=replies) as call:
            result = self.publish()
        self.assertEqual(result, dict(project="pam-chat", repo=REPO, pipeline=PIPELINE,
                                      job=COMMIT, commit=COMMIT, path="/turn.json"))
        calls = call.call_args_list
        self.assertEqual(calls[1].args, ("create", "repo", REPO, "--description", "Harness conversation " + CID))
        self.assertEqual(calls[2].args, ("create", "pipeline", "--file", "-", "--dry-run", "--raw"))
        self.assertEqual(calls[3].kwargs, calls[2].kwargs)
        spec = json.loads(calls[3].kwargs["data"])
        self.assertEqual(spec["description"], "Harness conversation " + CID)
        self.assertTrue(spec["autoscaling"])
        self.assertEqual(spec["reprocessSpec"], "every_job")
        self.assertIn("@sha256:", spec["transform"]["image"])
        self.assertNotIn("content never executed", json.dumps(spec))
        self.assertEqual(calls[5].args, ("list", "commit", REPO, "--origin", "user", "--raw"))
        self.assertEqual(calls[6].args, ("start", "commit", REPO + "@master", "--message", f"Harness turn {TID} {REV}"))
        self.assertEqual(calls[7].args, ("put", "file", f"{REPO}@{COMMIT}:/turn.json", "--file", "-"))
        self.assertEqual(calls[7].kwargs["data"], PAYLOAD)
        self.assertEqual(calls[11].args, ("wait", "job", f"{PIPELINE}@{COMMIT}", "--raw"))
        self.assertEqual(self.events[-1][1], result)
        self.assertIn("Verified", self.events[-1][0])
        self.assertNotIn("commit", self.events[0][1])

    def test_second_turn_reuses_resources_and_repeated_turn_only_verifies(self):
        for tid, expected_starts in (("f" * 32, 1), (TID, 0)):
            replies = [listing(), raw(revision()), previous(tid)]
            if expected_starts:
                replies.extend([COMMIT.encode(), b"", b""])
            with patch.object(self.client, "_call", side_effect=replies + verified()) as call:
                self.assertEqual(self.publish()["job"], COMMIT)
            ops = [item.args[0] for item in call.call_args_list]
            self.assertNotIn("create", ops)
            for op in ("start", "put", "finish"):
                self.assertEqual(ops.count(op), expected_starts)

    def test_malformed_scope_and_untrusted_data_never_reach_cli(self):
        with patch.object(self.client, "_call") as call:
            for cid, tid, packet in (("a/../b", TID, PAYLOAD), (CID, "", PAYLOAD), (CID, TID, b"x"),
                                     (CID, TID, b"[]"), (CID, TID, b'{"a":1,"a":2}'),
                                     (CID, TID, b"\xff"), (CID, TID, b"x" * 1048577)):
                with self.assertRaises(PipelineError):
                    self.client.publish(cid, tid, packet, lambda *_: None)
            call.assert_not_called()

    def test_collisions_partial_installation_drift_and_unfinished_work_block_writes(self):
        inv, current = listing(), raw(revision())
        changes = [
            [listing(CID[:16] + "f" * 16)], [inv.splitlines()[0]], [inv.replace(b"repoOwner", b"repoReader")],
            [inv, raw(revision() | {"stopped": True})], [inv, raw(revision() | {"version": "2"})],
            [inv, raw(revision() | {"effective_spec_json": "{}"})], [inv, current, previous(rev="0" * 32)],
            [inv, current, previous().replace(b'"finished"', b'"finishing"')],
            [inv, current, previous() + previous()], [inv, current, b"not-json"],
        ]
        for replies in changes:
            with patch.object(self.client, "_call", side_effect=replies) as call:
                with self.assertRaises(PipelineError):
                    self.publish()
                self.assertTrue(all(c.args[0] in ("list", "inspect") for c in call.call_args_list))
        with patch.object(self.client, "_call", side_effect=[b"", b"", b"{}"]) as call:
            with self.assertRaises(PipelineError):
                self.publish()
            self.assertIn("--dry-run", call.call_args.args)

    def test_reject_wrong_completed_job_input_lineage_content_or_digest(self):
        for index, old, new in ((0, b"finished", b"finishing"), (1, PAYLOAD, b"changed"),
                                (2, b"JOB_SUCCESS", b"JOB_FAILURE"), (2, b"master", b"other"),
                                (2, b"data_processed", b"data_recovered"),
                                (3, REV.encode(), b"0" * 32), (4, PAYLOAD, b"changed"),
                                (5, b"turn.json", b"other.json"), (6, REV.encode(), b"0" * 32)):
            replies = verified()
            self.assertIn(old, replies[index])
            replies[index] = replies[index].replace(old, new)
            with patch.object(self.client, "_call", side_effect=[listing(), raw(revision()), previous(), *replies]):
                with self.assertRaisesRegex(PipelineError, COMMIT):
                    self.publish()
        self.assertFalse(any("Verified" in text for text, _ in self.events))

    def test_lost_mutation_response_does_not_retry_or_surface_diagnostics(self):
        for index in (3, 4, 5):
            replies = [listing(), raw(revision()), b"", COMMIT.encode(), b""]
            responses = [subprocess.CompletedProcess([], 0, data) for data in replies[:index]]
            failure = subprocess.CalledProcessError(1, ["private"], stderr=b"private")
            with patch("subprocess.run", side_effect=responses + [failure]) as run:
                with self.assertRaisesRegex(PipelineError, TID) as error:
                    self.publish()
                self.assertEqual(run.call_count, index + 1)
                self.assertNotIn("private", str(error.exception))
                for command in run.call_args_list:
                    self.assertEqual(command.args[0][-2:], ["--project", "pam-chat"])
                    self.assertEqual(set(command.kwargs["env"]), {"HOME", "PACH_CONFIG"})
                    self.assertNotIn(PAYLOAD.decode(), command.args[0])
