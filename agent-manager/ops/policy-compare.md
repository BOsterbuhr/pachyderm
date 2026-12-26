# B31 offline policy comparison

Use this check to ask which **recorded events** would violate a proposed rule.
It can evaluate tool names, delegation depth, a shared turn budget and a required
OpenShell policy digest. It never sends a tool request. The only child process
is the [archive verifier's](archive.md) local OpenSSL signature check.

## Try the signed synthetic case

From the repository root, run the following with Python 3.11+ and OpenSSL.
The example creates a private temporary directory for the candidate and
the comparison. Keep both files separate from the signed archive.

```sh
set -eu
umask 077
review=$(mktemp -d)
cat > "$review/candidate.json" <<'JSON'
{
  "format": "pam-event-restrictions/v1",
  "require_policy_sha256": "d6e903e9ac56adab8a467122f18a5b95ad3ed2682893c8d512e865cf0a37ea34",
  "deny_tools": ["pps_run"],
  "max_depth": 3,
  "max_turns": 210
}
JSON
cd harness
python3 -B -S -m pach_harness.policy_compare ../evidence/signed \
  --trusted-key ../evidence/verify-public.pem \
  --snapshot-sha256 02c468baa55b20d96b55f6f60c46b1e21347883b13097680abe10e7a2814b6fc \
  --candidate "$review/candidate.json" > "$review/comparison.json"
cat "$review/comparison.json"
```

Expect 26 events checked and three differences. The candidate would block
Capacity's job at turn 10, Recovery's at 15 and the Coordinator's at 23.
The comparison identifies each event by sequence, actor and recorded tool.
The snapshot digest, original sandbox policy digest and candidate file digest
identify the exact inputs. The JSON result is unsigned.

## Interpretation and limits

- Obtain the trusted public key and expected snapshot SHA-256 independently
  from the custodian for a real review. The example pins are for the public
  fixture. Restrict access to authorized reviewers for that case.
- The archive must pass signature, exact inventory and completeness checks for
  a live pilot. The comparator also requires digest-pinned sandbox and job
  images and one sandbox policy revision. It uses only verified snapshot bytes.
- The five candidate fields are required. Supply a regular UTF-8 JSON file
  up to 4096 bytes. The required digest must have 64 lowercase hex digits.
  A mismatch flags every turn. Tool names must be unique members of the
  recorded tool contract. Root depth is 0. A depth limit of 0 through 3
  applies both to the proposed child at spawn and to recorded actors.
  The turn budget of 0 through 210 applies across the whole tree.
- Exit 0 means the comparison ran, including when differences exist. Exit 2
  blocks comparison on invalid inputs or failed verification. The command
  writes JSON to standard output. Save each result in a fresh location.
- Each event is evaluated independently, even after a proposed denial.
  The report cannot predict how agents would replan or whether later events
  would occur. The signed format omits grant history and raw tool arguments.
  It cannot reconstruct destination effects, approve a change, or prove
  completeness of events absent before signing. B30 remains a separate gate.
