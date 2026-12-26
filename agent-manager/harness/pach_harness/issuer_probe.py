"""Operator-only local OIDC binding drill. No tokens, cookies or claims in reports."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from http.client import HTTPSConnection
import base64
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlencode

from . import local_login as login, local_provider as provider, native_identity as identity
from . import native_pilot, native_review, pach_auth
from .pach_auth import _require
from .review_feed import ReviewFeed


CLIENT = "pam-pachd"
CASES = {"reviewer": "pam-tree-2464ba8829", "peer": "pam-tree-0fe9198965"}
_LIMIT = 65536


def _request(context, path, *, secret=None, code=None):
    headers = {"Accept": "application/json"}
    body = None
    if path == "/dex/token":
        _require(secret and code and login._ID.fullmatch(code), "invalid_exchange")
        body = urlencode(dict(grant_type="authorization_code", code=code,
                              redirect_uri=provider.CALLBACK)).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Authorization"] = "Basic " + base64.b64encode(f"{CLIENT}:{secret}".encode()).decode()
    else:
        _require(not secret and not code and path in ("/dex/.well-known/openid-configuration",
                                                      "/dex/keys"), "unexpected_dex_request")
    conn = HTTPSConnection("127.0.0.1", 15556, context=context, timeout=10)
    try:
        conn.request("POST" if body else "GET", path, headers=headers, body=body)
        with conn.getresponse() as response:
            data = response.read(_LIMIT + 1)
            _require(response.status == 200 and response.headers.get_content_type() == "application/json"
                     and 0 < len(data) <= _LIMIT, "dex_unavailable")
            return identity._object(data)
    finally:
        conn.close()


def _discovery(doc):
    _require(all(doc.get(k) == provider.ISSUER + suffix for k, suffix in (
        ("issuer", ""), ("authorization_endpoint", "/auth"), ("token_endpoint", "/token"),
        ("jwks_uri", "/keys"))) and isinstance(doc.get("id_token_signing_alg_values_supported"), list)
        and "RS256" in doc["id_token_signing_alg_values_supported"]
        and isinstance(doc.get("token_endpoint_auth_methods_supported"), list)
        and "client_secret_basic" in doc["token_endpoint_auth_methods_supported"], "untrusted_discovery")


def _public_key(token, jwks):
    """Only a key identifier comes from the token. Load keys from the pinned issuer."""
    import jwt
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    _require(isinstance(token, str) and 0 < len(token) <= 16384, "bad_id_token")
    header = jwt.get_unverified_header(token)
    keys = jwks["keys"]
    kid = header.get("kid")
    _require(header.get("alg") == "RS256" and type(kid) is str and login._ID.fullmatch(kid)
             and header.keys() <= {"alg", "kid", "typ"} and type(keys) is list and 1 <= len(keys) <= 16
             and len({k["kid"] for k in keys}) == len(keys), "ambiguous_issuer_keys")
    selected = [k for k in keys if k["kid"] == kid]
    _require(len(selected) == 1 and selected[0].keys() == {"kty", "kid", "alg", "use", "n", "e"}
             and (selected[0]["kty"], selected[0]["alg"], selected[0]["use"]) == ("RSA", "RS256", "sig"),
             "missing_signing_key")
    key = jwt.PyJWK.from_dict(selected[0], algorithm="RS256").key
    return key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


def _verify_login(token, public_key, nonce, email, policy):
    gate = identity.NativeIdentity(issuer=provider.ISSUER, audience=CLIENT,
                                   public_key=public_key, policy_path=policy)
    claims = gate._verify(token)
    _require(type(nonce) is str and 30 <= len(nonce) <= 64 and claims.get("nonce") == nonce
             and claims.get("email_verified") is True and claims.get("email") == email,
             "wrong_dex_identity")
    return gate, claims["sub"], claims["exp"]


def _authorize(context, profile, secret):
    nonce, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    query = dict(client_id=CLIENT, response_type="code", scope="openid email profile",
                 redirect_uri=provider.CALLBACK, nonce=nonce, state=state)

    def exchange(code):
        return _request(context, "/dex/token", secret=secret, code=code)["id_token"]

    token = login._browser(provider.ISSUER + "/auth?" + urlencode(query), context, profile, exchange=exchange)
    public = _public_key(token, _request(context, "/dex/keys"))
    return token, public, nonce


def _session(home, cli, deployment, token, email, expires):
    path = home / "config"
    login._write(path, login._config(deployment))
    result = subprocess.run([str(cli), "--no-color", "auth", "login", "--id-token"], cwd=home,
                            env={"HOME": str(home), "PACH_CONFIG": str(path), "TMPDIR": str(home)},
                            input=(token + "\n").encode(), timeout=20, umask=0o077, capture_output=True)
    _require(result.returncode == 0, "native_exchange_failed")
    session = login._session(cli, deployment, path, email)
    raw = pach_auth._read(cli, "auth", "whoami", token=session)
    _check_minute(raw, expires)
    return session


def _check_minute(raw, expires):
    # WhoAmI prints UTC minutes. The server floors the remaining TTL to seconds.
    expiry = datetime.strptime(raw.split("session expires: ")[1].strip(), "%d %b %y %H:%M UTC")
    _require(0 <= expires - expiry.replace(tzinfo=timezone.utc).timestamp() <= 60, "unexpected_session_ttl")


def _check_expiration(cli, pending):
    # Only bounded, previously verified sessions. Never accept a time-out or an
    # anonymous error as evidence of the session becoming unusable.
    for expires, session in sorted(pending, key=lambda pair: pair[0]):
        delay = expires + 2 - time.time()
        _require(-8 <= delay <= 302, "expiry_window_missed")
        if delay > 0:
            time.sleep(delay)
        _require(expires <= time.time() <= expires + 10, "expiry_window_missed")
        _require(native_pilot._revoked(cli, session, allow_expired=True), "expiry_denial_missing")
        _require(time.time() <= expires + 10, "expiry_window_missed")


def _denied(check):
    try:
        check()
    except identity.IdentityDenied:
        return
    raise pach_auth.Blocked("expected_denial_missing")


def _exercise(context, root, folder, pin, name, secret, enrolled):
    cli, native = root / "bin/pachctl", root / "native"
    project = CASES[name]
    email = name + "@pam.local"
    profile = native_pilot._private(native / "oidc" / (name + ".json"))
    _require(profile.keys() == {"email", "password"} and profile["email"] == email
             and type(profile["password"]) is str and len(profile["password"]) == 40, "wrong_profile")
    raw, public, nonce = _authorize(context, profile, secret)
    policy = folder / "observer.json"
    gate, subject, expires = _verify_login(raw, public, nonce, email, policy)
    expected = identity.Principal(subject, "synthetic", project, "observer", "user:" + email)
    if enrolled is not None:
        _require(enrolled == expected, "subject_changed")
    session = _session(folder, cli, pin["deployment_id"], raw, email, expires)
    native_gate = native_review.NativeReviewer(cli, pin, native / (project + "-review.json"), host_step=True)
    scope = dict(tenant=expected.tenant, project=project, role=expected.role)
    caller = native_gate(session, **scope)
    _require(caller.principal == expected.principal, "native_identity_changed")
    row = asdict(expected)
    login._write(policy, dict(schema=1, principals=[row], revoked=[]))

    def verify(pair, **required):
        token, live_session = pair
        actual = native_gate(live_session, **required)
        return gate.authorize(token, principal=actual.principal, **required)

    case = root / project
    db = case / "tree.db"
    _require(stat.S_ISDIR(case.lstat().st_mode) and stat.S_ISREG(db.lstat().st_mode), "invalid_case")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        (run,), = conn.execute("SELECT run_id FROM runs LIMIT 2").fetchall()
    feed = ReviewFeed(db, policy, verify, pilot_project=project, host_step=True)
    view = feed.read(run, (raw, session))
    _require(len(view["events"]) == 8 and len(view["agents"]) == 2 and len(view["jobs"]) == 1,
             "review_mismatch")
    checked = dict(principal=caller.principal, **scope)
    other = next(k for k in CASES if k != name)
    for field, value in (("tenant", "unmapped"), ("role", "manager"),
                         ("project", CASES[other]), ("principal", "user:" + other + "@pam.local")):
        _denied(lambda: gate.authorize(raw, **(checked | {field: value})))
    for iss, aud in ((provider.ISSUER + "-other", CLIENT), (provider.ISSUER, CLIENT + "-other")):
        wrong = identity.NativeIdentity(issuer=iss, audience=aud, public_key=public, policy_path=policy)
        _denied(lambda: wrong.authorize(raw, **checked))
    revoked = folder / "revoked.json"
    login._write(revoked, dict(schema=1, principals=[row], revoked=[subject]))
    os.replace(revoked, policy)
    _denied(lambda: gate.authorize(raw, **checked))
    try:
        feed.read(run, (raw, session), after=8)
    except PermissionError:
        pass
    else:
        raise pach_auth.Blocked("revoked_poll_allowed")
    _require(native_gate(session, **scope) == caller, "native_session_unavailable")
    return expected, (expires, session)


def _run(root, *, enroll, expiry=False):
    _require(not (enroll and expiry), "invalid_mode")
    native = root / "native"
    path = native / "oidc"
    for directory in (root, native, path):
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                 and stat.S_IMODE(meta.st_mode) == 0o700, "unsafe_directory")
    cli = root / "bin/pachctl"
    login.PilotCluster(root, "pam-d-0000000000")
    pin = native_pilot._private(native / "cluster.json")
    login._cluster(cli, pin)
    pach_auth._read(cli, "auth", "whoami")
    ca = path / "ca.crt"
    meta = ca.lstat()
    _require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
             and not meta.st_mode & 0o022, "unsafe_ca")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=ca)
    _discovery(_request(context, "/dex/.well-known/openid-configuration"))
    secret = native_pilot._private(path / "clients.json")["secret"]
    target = path / "subjects.json"
    if enroll:
        _require(not os.path.lexists(target), "already_enrolled")
    else:
        registered = native_pilot._private(target)
        _require(registered.keys() == {"schema", "principals", "revoked"}
                 and type(registered["schema"]) is int and registered["schema"] == 1
                 and registered["revoked"] == [] and len(registered["principals"]) == 2,
                 "inactive_binding")
    with tempfile.TemporaryDirectory(dir=native, prefix=".validate-") as tmp:
        principals, pending = [], []
        for idx, name in enumerate(CASES):
            folder = Path(tmp) / name
            folder.mkdir(mode=0o700)
            expected = None if enroll else identity.Principal(**registered["principals"][idx])
            entry, pair = _exercise(context, root, folder, pin, name, secret, expected)
            principals.append(asdict(entry))
            if expiry:
                pending.append(pair)
        if expiry:
            _check_expiration(cli, pending)
        login._cluster(cli, pin)
        pach_auth._read(cli, "auth", "whoami")
        _require(len({p["subject"] for p in principals}) == 2, "subject_collision")
        if enroll:
            staged = Path(tmp) / "subjects"
            login._write(staged, dict(schema=1, principals=principals, revoked=[]))
            os.link(staged, target)
        else:
            _require(native_pilot._private(target) == registered, "changed_registration")
    return dict(schema=1, status="enrolled" if enroll else "verified", issuer="local-dex",
                audience=CLIENT, profiles=len(CASES), signature="RS256", native_exchange="id-token",
                native_expiry_minute_consistent=True, observer_events_per_profile=8,
                native_denied_within_10s_after_expiry=True if expiry else None,
                denied_per_profile=["issuer", "audience", "principal", "project", "tenant", "role",
                                    "revoked_mapping", "revoked_cursor"],
                policy_revocation="temporary copy", original_sessions_replaced=False)


def main(argv=None):
    parser = pach_auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("action", choices=("enroll", "check", "expiry"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        report = _run(args.runtime.resolve(strict=True), enroll=args.action == "enroll",
                      expiry=args.action == "expiry")
    except pach_auth.Blocked as error:
        report = dict(status="blocked", reason=str(error))
    except Exception:
        report = dict(status="blocked", reason="identity_unverified")
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
