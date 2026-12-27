#!/usr/bin/env python3
"""Keep the pinned Pachyderm chart's S3 credentials out of Helm release history."""
import argparse
from base64 import b64decode
from pathlib import Path
import re
import sys


SOURCE = b"# Source: pachyderm/templates/pachd/storage-secret.yaml"
CREDENTIALS = {b"AMAZON_ID", b"AMAZON_SECRET", b"AMAZON_TOKEN", b"AWS_ACCESS_KEY_ID",
               b"AWS_SECRET_ACCESS_KEY", b"AWS_SESSION_TOKEN"}
SETTINGS = set(b"""AMAZON_BUCKET AMAZON_DISTRIBUTION AMAZON_REGION AWS_REGION CUSTOM_ENDPOINT
DISABLE_SSL OBJ_LOG_OPTS MAX_UPLOAD_PARTS NO_VERIFY_SSL PART_SIZE RETRIES REVERSE TIMEOUT
UPLOAD_ACL""".split())


def extract(manifests, *, files=False):
    # Preserve all other documents byte for byte, including their source comments.
    docs = re.split(br"(?m)(?=^---[ \t]*\r?$)", manifests)
    matches = [doc for doc in docs if SOURCE in doc.splitlines()]
    if len(matches) != 1:
        raise ValueError("Expected one Pachyderm 2.12.2 storage Secret.")
    doc = matches[0]
    # Helm 3 --dry-run=client --hide-secret strips Secrets before post-rendering.
    if not files and doc.splitlines() == [b"---", SOURCE, b"# HIDDEN: The Secret output has been suppressed"]:
        return manifests, {}
    header, _, settings = doc.partition(b"\ndata:\n")
    if not {b"kind: Secret", b"  name: pachyderm-storage-secret"} <= set(header.splitlines()):
        raise ValueError("Unexpected storage manifest.")
    data = {}
    for line in settings.splitlines():
        if not line.strip() or line.startswith(b"  #"):
            continue
        match = re.fullmatch(br'  ([A-Z_]+): "([A-Za-z0-9+/=]*)"', line)
        if not match or match[1] in data:
            raise ValueError("Unexpected storage manifest format.")
        data[match[1]] = b64decode(match[2], validate=True)
    if set(data) != CREDENTIALS | SETTINGS:
        raise ValueError("Expected Pachyderm 2.12.2 AMAZON fields.")
    if any(data[key] for key in CREDENTIALS):
        raise ValueError("Supply S3 credentials through Kubernetes only.")
    docs.remove(doc)
    return b"".join(docs), {key.decode(): data[key] for key in SETTINGS}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-files", type=Path,
                        help="Write only non-credential S3 settings to a new directory.")
    args = parser.parse_args()
    if not args.storage_files and sys.stdout.isatty():
        parser.error("Use this filter as a Helm post-renderer.")
    try:
        manifests, settings = extract(sys.stdin.buffer.read(), files=bool(args.storage_files))
        if args.storage_files:
            args.storage_files.mkdir(mode=0o700)
            for name, value in settings.items():
                (args.storage_files / name).write_bytes(value)
        else:
            sys.stdout.buffer.write(manifests)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
