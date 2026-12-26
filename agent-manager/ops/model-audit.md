# Match Astra invocation records to a completed host review

The offline check covers the accepted proposals of one [host-step case](host-step.md).
It uses the closed checkpoint and journals on the trusted host. It does not
contact a model, open a native session, run a VM or change the case. Use
[host readback](host-readback.md) separately to verify stopped jobs and file bytes.

## Inputs from an independent audit source

Obtain the approved issuer's current PEM public key through a trusted channel.
Check the issuer's control of the invocation log and its key status before use.
Get the expected project, run ID and evidence digest from a trusted register.
Keep the public key, audit directory and private host runtime separate. Do not
create the audit record from the checkpoint under review. An operator's model
selection alone leaves model attribution unverified.

The audit directory contains exactly two regular files.

| File | Contents |
| --- | --- |
| `invocations.json` | Up to 16 KiB of canonical UTF-8 JSON with no trailing newline |
| `invocations.sig` | Up to 1 KiB of detached binary signature over the exact JSON bytes, compatible with `openssl dgst -sha256 -verify` |

Use the [retention receipt](custody.md) digest convention. Hash each file with
SHA-256. Concatenate the two **binary** digests in the table order, then take
SHA-256 of the 64 bytes and encode the result in lowercase hexadecimal. Obtain
that value independently of the received files.

The complete JSON object has five fields. Set `schema` to the integer 1 and
`model` to `gpt-6.3-astra`. Use the original `project` and `run_id` strings.
Supply `invocations` in accepted turn order, one entry for each proposal,
up to 32. Each entry has exactly these fields.

| Field | Value recorded by the audit source |
| --- | --- |
| `invocation_id` | Distinct, case-sensitive provider response identifier. Use 1–128 ASCII characters, starting with a letter or digit, then letters, digits or `_.:-`. |
| `actor` | Active agent ID from the host frame, such as `a1` or `a2` |
| `step_id` | Exact step ID echoed by the proposal |
| `proposal_sha256` | Lowercase SHA-256 hex of the canonical proposal object with `step_id`, `tool`, `args` and `reason`, before resolving handles |

For both objects use Python's
`json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")`.
Exclude prompts, tool results, private keys, provider credentials and raw proposals
from the audit package. The verifier accepts one PEM `PUBLIC KEY` for OpenSSL.

## Check one review

Run from `harness` with Python 3.11+ and OpenSSL. Supply the original host runtime
and the independently selected inputs above.

```sh
python3 -B -S -m pach_harness.model_audit \
  --runtime "$RUNTIME" --project "$PROJECT" --run-id "$RUN_ID" \
  --audit-dir "$AUDIT_DIR" --trusted-key "$ISSUER_PUBLIC_KEY" \
  --audit-sha256 "$AUDIT_SHA256"
```

Exit 0 with `status=matched` means the pinned signature verified under the
supplied key and each recorded proposal matched replay in its original scope.
Check `accepted_steps` against the expected turn count. The result covers only
accepted turns. Rejected attempts, hidden model calls, separate human ownership,
issuer independence and deployment effects require other evidence.

Exit 1 with `status=hold` means the evidence could not be verified. Preserve
the original case. Check for active writers, changed records, wrong pins or
incomplete issuer coverage. Obtain missing material from its source. Never
replay a tool or sign local history to resolve a mismatch. The
[pilot release checks](../planning/model-review.md) still apply.
