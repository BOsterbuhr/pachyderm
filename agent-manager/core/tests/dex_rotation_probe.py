"""Verifier entry point inside the isolated container. Report only fixed result codes."""
import json
from pathlib import Path
import ssl
import sys
import time


def _require(condition):
    if not condition:
        raise ValueError("unverified")


def exercise(probe, jwt, context, profile, secret, policy, *, clock=time, progress=lambda stage: None):
    deadline = clock.monotonic() + 110

    def wait():
        _require(clock.monotonic() < deadline)
        clock.sleep(1)

    progress("discovery")
    ready = clock.monotonic() + 15
    while True:
        try:
            discovery = probe._request(context, "/dex/.well-known/openid-configuration")
            break
        except ConnectionRefusedError:
            _require(clock.monotonic() < ready)
            wait()
    probe._discovery(discovery)

    def login():
        token, public, nonce = probe._authorize(context, profile, secret)
        _, subject, expires = probe._verify_login(token, public, nonce, profile["email"], policy)
        _require(0 < expires - clock.time() <= 31)
        return token, public, nonce, subject

    progress("login")
    first, old_key, nonce, subject = login()
    old_id = jwt.get_unverified_header(first)["kid"]
    progress("new_key")
    while True:
        wait()
        keys = probe._request(context, "/dex/keys")
        if not any(k["kid"] != old_id for k in keys["keys"]):
            continue
        second, new_key, new_nonce, who = login()
        _require(who == subject and new_nonce != nonce)
        if new_key != old_key:
            break
    _require(jwt.get_unverified_header(second)["kid"] != old_id)
    progress("wrong_key")
    try:
        probe._verify_login(second, old_key, new_nonce, profile["email"], policy)
    except jwt.exceptions.InvalidSignatureError:
        pass
    else:
        raise ValueError("wrong key accepted")

    # Dex retains a previous verification key while its tokens may still be valid.
    progress("retirement")
    while True:
        keys = probe._request(context, "/dex/keys")
        if all(k["kid"] != old_id for k in keys["keys"]):
            break
        wait()
    try:
        probe._public_key(first, keys)
    except probe.pach_auth.Blocked as exc:
        _require(str(exc) == "missing_signing_key")
    else:
        raise ValueError("retired key selected")
    progress("expiry")
    try:
        probe._verify_login(first, old_key, nonce, profile["email"], policy)
    except jwt.exceptions.ExpiredSignatureError:
        pass
    else:
        raise ValueError("old token valid")
    progress("renewal")
    current, public, _, who = login()
    _require(who == subject and public != old_key and jwt.get_unverified_header(current)["kid"] != old_id)
    _require(clock.monotonic() <= deadline)


def _isolated(network):
    up = {device.name for device in network.iterdir()
          if device.is_dir() and int((device / "flags").read_text(), 16) & 1}
    _require(up == {"lo"})


def main():
    stage = "network"

    def progress(value):
        nonlocal stage
        stage = value

    try:
        _isolated(Path("/sys/class/net"))
        progress("dependencies")
        sys.path.insert(0, "/tmp/deps")
        import jwt
        from pach_harness import issuer_probe

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile="/tmp/ca.crt")
        credentials = json.loads(Path("/tmp/login.json").read_bytes())
        exercise(issuer_probe, jwt, context, credentials["profile"], credentials["secret"],
                 Path("/tmp/policy"), progress=progress)
    except Exception:
        print(stage)
        return 1
    print("rotation_verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
