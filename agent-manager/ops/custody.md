# Verify a retention receipt offline

A custodian signs a separate record for one version of the [public archive](archive.md).
The reviewer checks two signatures and compares both the expected run ID and an
independently supplied receipt digest. The receipt binds each of the three file
names to its object version, length and SHA-256 digest, including the original
manifest signature. Re-signing the same snapshot changes the retained bytes.

This exercise uses synthetic data, Python 3.11+ and OpenSSL with EC support.
Run it from `agent-manager/harness`. Temporary keys and records stay outside Git.

```sh
python3 -B -S -W error -m unittest discover -s tests -p test_custody.py -v
```

## Establish trust

Keep the archive signer, custodian and reviewer separate. The reviewer needs
a trusted clock, an authentic current policy, both public keys and a record
of the expected run ID and current receipt digest from an independent channel.
Keep all of those inputs outside the archive and receipt directories. Neither
directory can supply a trusted key. The test simulates these roles on one host.

Use dedicated P-256 keys. The policy owner fingerprints each authenticated
public PEM using SHA-256 over normalized DER SubjectPublicKeyInfo. For each
public key, set `PUBLIC` to its path and use a fresh private working directory.

```sh
openssl ec -pubin -in "$PUBLIC" -pubout -conv_form uncompressed -param_enc named_curve -outform DER -out public.der &&
openssl dgst -sha256 public.der
```

Set `POLICY` to the policy file. Substitute approved lowercase hex fingerprints
and the policy expiry in UTC Unix seconds. The example values are placeholders.

```json
{
  "format": "pach-retention-trust/v1",
  "archive_keys": ["<archive public key fingerprint>"],
  "custody_keys": ["<custodian public key fingerprint>"],
  "revoked": [],
  "valid_until": 1900000000
}
```

For rotation, add each successor to its own role and retain approved historical
keys for review. The two lists must be disjoint. Put a compromised fingerprint
in `revoked` to block both new and historical use immediately upon policy refresh.
Replace the policy through the trusted channel before it expires. An offline
reviewer cannot discover a newer policy or receipt on its own.

## Record the custodian's observation

The custodian reads back the exact retained object versions. Set `ARCHIVE`
to that copy, `ARCHIVE_PUB` and `CUSTODY_PUB` to the public PEMs and `RECORD`
to a local JSON file with these fields. Replace the example values with
the expected run, case version, opaque object versions, deadline in UTC Unix
seconds and observed hold state. Never put access URLs or credentials here.

```json
{
  "run_id": "synthetic-run",
  "version": "case-v1",
  "objects": {
    "manifest.json": "v7",
    "manifest.sig": "v8",
    "snapshot.json": "v9"
  },
  "retain_until": 1900000000,
  "hold": false
}
```

On the isolated signing host only, point `CUSTODY_PRIVATE` to the custodian's
disposable signing PEM and `RECEIPT` to a fresh directory path outside the
archive. The command verifies the archive before signing. Preserve the original
archive and the two new files, `receipt.json` and `receipt.sig`.

```sh
python3 -B -S -m pach_harness.custody issue "$ARCHIVE" "$RECEIPT" \
  --archive-key "$ARCHIVE_PUB" --custody-key "$CUSTODY_PUB" --trust "$POLICY" \
  --record "$RECORD" --signing-key "$CUSTODY_PRIVATE"
```

Store the reported `receipt_sha256` in the independent case register with the
expected run ID. It is SHA-256 of the concatenated binary SHA-256 digests of
`receipt.json` followed by `receipt.sig`. On a hold, authorized release or
renewal, issue a fresh receipt and update the register. Keep previous versions
and the change history. A receipt signed before a hold may still have a valid
signature. The current pin prevents substitution during review.

## Review without network access

Set `RUN_ID` and `PIN` from the independent register. On the review host use the
public keys and policy only. The CLI omits snapshot contents. The Python
function `pach_harness.custody.verify_custody` also returns the reconstructed
snapshot for local inspection.

```sh
python3 -B -S -m pach_harness.custody verify "$ARCHIVE" "$RECEIPT" \
  --archive-key "$ARCHIVE_PUB" --custody-key "$CUSTODY_PUB" --trust "$POLICY" \
  --run-id "$RUN_ID" --receipt-sha256 "$PIN"
```

| Exit | Interpretation |
| --- | --- |
| 0 | Signatures verified, no detected gaps, retention reported active or held. A hold takes precedence over the deadline. |
| 1 | Valid signatures with recorded gaps or an expired deadline and no hold. Preserve the evidence and investigate. |
| 2 | Verification failed. Check the independent inputs, clock and retained versions. Recover a fresh copy without overwriting the rejected one. |

The verifier rejects future receipts and receipts predating recorded events at
one-second resolution. A valid signature attributes a statement to a key holder.
Storage enforcement and target effects remain unknown. This procedure cannot
check an object lock, prove who controls the keys, authenticate the register,
enforce holds, delete expired objects or recover a database. No expiry result
authorizes deletion. If custody checks fail, keep the case on hold. The original
archive verifier remains available for diagnosing its signed contents.
