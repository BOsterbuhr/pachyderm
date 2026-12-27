#!/usr/bin/env python3
"""Prepare the publisher, database and distinct mTLS identities outside Helm."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import tempfile


def private(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Use a private regular file (0600) for credentials.")
    return path.read_text(encoding="ascii").strip()


def identities(root, host, days):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=temp, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)

    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        # Each installation has its own CA. Do not retain or upload its signing key.
        openssl("req", "-x509", *key, "-days", str(days), "-subj", "/CN=Agent Manager CA",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash",
                "-keyout", "ca.key", "-out", "ca.crt")
        pins = {}
        for role, dest in (("server", root / "manager"), ("worker", root / "worker"),
                           ("manager", root / "client/native/platform/manager")):
            dest.mkdir(mode=0o700, parents=True)
            (dest / "ca.crt").write_bytes((work / "ca.crt").read_bytes())
            openssl("req", "-new", *key, "-subj", f"/CN=pam-{role}", "-keyout",
                    str(dest / "tls.key"), "-out", "request.csr")
            usage = (f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1,DNS:{host}\n"
                     if role == "server" else "extendedKeyUsage=clientAuth\n")
            (work / "leaf.cnf").write_text(usage + "basicConstraints=critical,CA:FALSE\n"
                                         "keyUsage=critical,digitalSignature\n"
                                         "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
            openssl("x509", "-req", "-in", "request.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                    "-CAcreateserial", "-days", str(days), "-extfile", "leaf.cnf",
                    "-out", str(dest / "tls.crt"))
            if role != "server":
                cert = ssl.PEM_cert_to_DER_cert((dest / "tls.crt").read_text())
                pins[role] = hashlib.sha256(cert).hexdigest()
        (root / "manager/pins").write_text(json.dumps(pins))


def dns(value):
    return len(value) <= 253 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x)
                                     for x in value.split("."))


def generate(args):
    token = private(args.token_file)
    password = private(args.database_password_file) if args.database_password_file else secrets.token_hex(32)
    address = re.fullmatch(r"(grpcs?)://([a-z0-9.-]+):([1-9][0-9]{0,4})", args.address)
    if not (address and dns(address[2]) and int(address[3]) <= 65535 and dns(args.manager_host)
            and re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,15}[a-z0-9])?", args.project)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", args.deployment_id)
            and re.fullmatch(r"[0-9a-f]{32}", token) and re.fullmatch(r"[0-9a-f]{64}", password)
            and 1 <= args.days <= 365 and 1024 <= args.client_port <= 65535):
        raise ValueError("Invalid DNS name, project, address, ID, credential format, validity or port.")
    context = dict(pachd_address=args.address, cluster_deployment_id=args.deployment_id,
                   project=args.project, session_token=token)
    if args.server_ca:
        if address[1] != "grpcs":
            raise ValueError("A custom CA requires grpcs.")
        ca = args.server_ca.read_bytes()
        if b"PRIVATE KEY" in ca:
            raise ValueError("Only the public pachd CA may be supplied.")
        ssl.create_default_context(cadata=ca.decode("ascii"))
        context["server_cas"] = base64.b64encode(ca).decode("ascii")

    root = args.out.absolute()
    root.mkdir(mode=0o700)
    identities(root, args.manager_host, args.days)
    config = dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=context)))
    (root / "manager/config").write_text(json.dumps(config))
    (root / "manager/password").write_text(password + "\n")
    (root / "client/native/platform/manager/port").write_text(str(args.client_port) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new private directory outside the repository")
    parser.add_argument("--token-file", type=Path, required=True, help="project writer robot token only")
    parser.add_argument("--manager-host", required=True, help="release.namespace.svc.cluster.local")
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--address", required=True, help="Pachyderm gRPC address as seen in Kubernetes")
    parser.add_argument("--server-ca", type=Path, help="optional public CA PEM for grpcs")
    parser.add_argument("--database-password-file", type=Path, help="required for rotation on an existing volume")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--client-port", type=int, default=18082)
    os.umask(0o077)
    args = parser.parse_args()
    try:
        generate(args)
    except FileExistsError:
        parser.error("Destination already exists. Preserve the previous credentials.")
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.error("Cannot generate credentials. Check the inputs, permissions and OpenSSL installation.")
    print("Created private manager, worker and client directories. Keep the client outside the cluster.")


if __name__ == "__main__":
    main()
