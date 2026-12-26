"""Local pilot only. Log in one synthetic user through pachd and the dedicated Dex.

Requires the pinned Docker Desktop release and loopback port forwards. Keep
native/oidc/{reviewer,peer}.json and the resulting session files private.
No administrator configuration or credentials from the environment are used.
"""

from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPSConnection
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import select
import ssl
import stat
import subprocess
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request

from . import pach_auth as auth
from .native_pilot import PilotCluster, SCOPE, _private
from .pach_auth import Blocked, _require


_USERS = ("reviewer", "peer")
_ADDRESS = "grpc://127.0.0.1:30650"
_ISSUER = f"https://pam-dex.{SCOPE}.svc:5556"
_BROWSER = "https://127.0.0.1:15556"
_CALLBACK = "http://127.0.0.1:30657/authorization-code/callback"
_LOGIN = "/dex/auth/local/login"
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_LIMIT = 128 * 1024


def _query(url):
    pairs = parse_qsl(urlsplit(url).query, strict_parsing=True, keep_blank_values=True,
                      errors="strict", max_num_fields=12)
    _require(len(dict(pairs)) == len(pairs), "duplicate_parameter")
    return dict(pairs)


def _dex_url(url, *paths):
    # Rewrite only this issuer's absolute redirects. Never use a response-supplied
    # hostname, port, protocol, proxy or general-purpose redirect handler.
    _require(isinstance(url, str) and re.fullmatch(r"[!-~]{1,16384}", url)
             and "#" not in url and "\\" not in url, "invalid_dex_url")
    if url.startswith("/"):
        url = _BROWSER + url
    parts = urlsplit(url)
    _require(f"{parts.scheme}://{parts.netloc}" in (_BROWSER, _ISSUER)
             and parts.path in paths, "untrusted_dex_destination")
    return _BROWSER + parts.path + "?" + parts.query


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "form":
            _require(self.current is None, "unexpected_form")
            self.current = (fields, {})
        elif tag == "input" and self.current is not None and "name" in fields:
            inputs = self.current[1]
            _require(fields["name"] not in inputs, "duplicate_form_field")
            inputs[fields["name"]] = fields.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form" and self.current is not None:
            self.forms.append(self.current)
            self.current = None


def _form(html, url, expected):
    parser = _Forms()
    parser.feed(html.decode("utf-8"))
    parser.close()
    matches = []
    for attrs, inputs in parser.forms:
        if attrs.get("method", "").lower() == "post" and expected.items() <= inputs.items():
            action = attrs.get("action") or url
            matches.append(_dex_url(action, urlsplit(url).path))
    _require(matches == [url], "unexpected_dex_form")


def _dex_request(context, cookies, url, *, post=None, form=False):
    parts = urlsplit(url)
    _require(url.startswith(_BROWSER + "/dex/"), "unexpected_dex_origin")
    req = Request(url)
    cookies.add_cookie_header(req)
    headers = dict(req.header_items())
    body = None
    if post is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Origin"] = _BROWSER
        body = urlencode(post).encode("ascii")
    conn = HTTPSConnection("127.0.0.1", 15556, timeout=10, context=context)
    try:
        conn.request("POST" if post is not None else "GET", parts.path + "?" + parts.query,
                     body=body, headers=headers)
        with conn.getresponse() as response:
            cookies.extract_cookies(response, req)
            if form:
                _require(response.status == 200, "dex_form_unavailable")
                content = response.read(_LIMIT + 1)
                _require(len(content) <= _LIMIT, "oversize_dex_form")
                return content
            locations = response.headers.get_all("Location", [])
            _require(response.status in (302, 303) and len(locations) == 1, "dex_redirect_failed")
            return locations[0]
    finally:
        conn.close()


def _callback_parameters(url, state):
    _require(url.startswith(_CALLBACK + "?") and re.fullmatch(r"[!-~]{1,4096}", url)
             and "#" not in url, "wrong_callback")
    q = _query(url)
    _require(q.keys() == {"code", "state"} and _ID.fullmatch(q["code"]) and q["state"] == state,
             "callback_mismatch")
    return q


def _callback(url, state):
    q = _callback_parameters(url, state)
    # A separate connection deliberately carries no cookies, password or auth headers.
    conn = HTTPConnection("127.0.0.1", 30657, timeout=15)
    try:
        conn.request("GET", "/authorization-code/callback?" + urlencode(q))
        with conn.getresponse() as response:
            _require(response.status == 200 and response.read(256) ==
                     b"You are now logged in. Go back to the terminal to use Pachyderm!",
                     "pachd_callback_failed")
    finally:
        conn.close()


def _browser(url, context, credentials, *, exchange=None):
    cookies = CookieJar()

    def request(url, **kwargs):
        return _dex_request(context, cookies, url, **kwargs)

    url = _dex_url(url, "/dex/auth")
    q = _query(url)
    _require(q.keys() == {"client_id", "response_type", "scope", "redirect_uri", "state", "nonce"}
             and q["client_id"] == "pam-pachd" and q["response_type"] == "code"
             and q["redirect_uri"] == _CALLBACK and q["state"] != q["nonce"]
             and all(re.fullmatch(r"[a-zA-Z0-9_-]{30,64}", q[k]) for k in ("state", "nonce"))
             and {"openid", "email"} <= set(q["scope"].split()) <= {"openid", "email", "profile", "groups"},
             "unexpected_authorization_request")
    connector = _dex_url(request(url), "/dex/auth/local")
    _require(_query(connector) == q, "connector_request_changed")
    login = _dex_url(request(connector), _LOGIN)
    params = _query(login)
    request_id = params.get("state", "")
    _require(params.keys() <= {"state", "back"} and _ID.fullmatch(request_id), "wrong_dex_request")
    _form(request(login, form=True), login, {"login": "", "password": ""})
    location = request(login, post={"login": credentials["email"], "password": credentials["password"]})
    # Dex 2.46 returns to /auth after login and again after optional consent.
    approved = False
    for _ in range(4):
        if location.startswith(_CALLBACK + "?"):
            if exchange is not None:
                return exchange(_callback_parameters(location, q["state"])["code"])
            return _callback(location, q["state"])
        step = _dex_url(location, "/dex/auth", "/dex/approval")
        params = _query(step)
        _require(params.keys() == {"req", "hmac"} and params["req"] == request_id
                 and _ID.fullmatch(params["hmac"]), "wrong_dex_continuation")
        if urlsplit(step).path == "/dex/approval":
            _require(not approved, "repeated_consent")
            consent = {"req": request_id, "approval": "approve"}
            _form(request(step, form=True), step, consent)
            location = request(step, post=consent)
            approved = True
        else:
            location = request(step)
    raise Blocked("excessive_auth_redirects")


def _login_url(stdout):
    deadline = time.monotonic() + 15
    pending = b""
    while len(pending) < 16384:
        ready, _, _ = select.select([stdout], [], [], max(0, deadline - time.monotonic()))
        _require(ready, "login_url_timeout")
        chunk = os.read(stdout.fileno(), 4096)
        _require(chunk, "login_url_missing")
        pending += chunk
        for line in pending.split(b"\n")[:-1]:
            if line.startswith((b"http:", b"https:")):
                return line.decode("ascii")
    raise Blocked("login_output_too_large")


def _exchange(cli, config, context, credentials):
    home = str(config.parent)
    env = {"HOME": home, "TMPDIR": home, "PACH_CONFIG": str(config)}
    with subprocess.Popen([str(cli), "--no-color", "auth", "login", "--no-browser"],
                          env=env, cwd=home, umask=0o077, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            _browser(_login_url(proc.stdout), context, credentials)
            _require(proc.wait(timeout=15) == 0, "pachctl_login_failed")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _cluster(cli, pin):
    info = auth._object(auth._read(cli, "inspect", "cluster", "--raw"))
    _require(pin.get("namespace") == SCOPE and
             all(isinstance(pin.get(k), str) and pin[k] and info.get(k) == pin[k]
                 for k in ("id", "deployment_id"))
             and not info.get("paused") and not info.get("pending_restart"), "cluster_mismatch")


def _config(deployment, token=None):
    ctx = dict(pachd_address=_ADDRESS, cluster_deployment_id=deployment)
    if token is not None:
        ctx["session_token"] = token
    return dict(v2=dict(active_context="pam", metrics=False, contexts=dict(pam=ctx)))


def _session(cli, deployment, path, email):
    _require(stat.S_IMODE(path.lstat().st_mode) == 0o600, "unsafe_session")
    cfg = _private(path)["v2"]
    ctx = cfg["contexts"]["pam"]
    token = ctx["session_token"]
    _require(cfg["active_context"] == "pam" and set(cfg["contexts"]) == {"pam"}
             and ctx["pachd_address"] == _ADDRESS and ctx["cluster_deployment_id"] == deployment
             and re.fullmatch(r"[a-f0-9]{32}", token), "unexpected_session_context")
    result = auth._read(cli, "auth", "whoami", token=token)
    match = re.fullmatch(r'You are "user:' + re.escape(email) + r'"\nsession expires: (.+)\n', result)
    _require(match, "wrong_session_principal")
    expires = datetime.strptime(match[1], "%d %b %y %H:%M UTC").replace(tzinfo=timezone.utc)
    _require(expires > datetime.now(timezone.utc), "session_expired")
    return token


def _write(path, config):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(config, stream)


def _login(root, name, replace):
    _require(name in _USERS, "unexpected_pilot_user")
    email = f"{name}@pam.local"
    native = root / "native"
    oidc = native / "oidc"
    for directory in (root, native, oidc):
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                 and stat.S_IMODE(meta.st_mode) == 0o700, "unsafe_operator_directory")
    cli = root / "bin/pachctl"
    PilotCluster(root, "pam-d-0000000000")
    pin = _private(native / "cluster.json")
    _cluster(cli, pin)
    auth._read(cli, "auth", "whoami")  # Require rejection without credentials.
    deployment = pin["deployment_id"]
    destination = native / f"{name}-session.json"
    previous = None
    if os.path.lexists(destination):
        _require(replace, "session_exists")
        previous = destination.lstat()
        _session(cli, deployment, destination, email)
    credentials = _private(oidc / f"{name}.json")
    _require(credentials.keys() == {"email", "password"} and credentials["email"] == email
             and isinstance(credentials["password"], str) and credentials["password"], "wrong_login_profile")
    ca = oidc / "ca.crt"
    meta = ca.lstat()
    _require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
             and not meta.st_mode & 0o022, "unsafe_dex_ca")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=ca)
    with tempfile.TemporaryDirectory(dir=native, prefix=".login-") as directory:
        path = Path(directory) / "config"
        _write(path, _config(deployment))
        _exchange(cli, path, context, credentials)
        _cluster(cli, pin)
        token = _session(cli, deployment, path, email)
        clean = Path(directory) / "verified"
        _write(clean, _config(deployment, token))
        if previous is None:
            os.link(clean, destination)  # Atomic create without clobbering a concurrent login.
        else:
            current = destination.lstat()
            _require(os.path.samestat(current, previous) and current.st_ctime_ns == previous.st_ctime_ns,
                     "session_changed")
            os.replace(clean, destination)
    return destination


def login(root: Path, name: str, *, replace=False) -> Path:
    """Return the private config path only after an exact, unexpired WhoAmI."""
    try:
        return _login(Path(root).resolve(strict=True), name, replace)
    except Blocked:
        raise
    except Exception:
        raise Blocked("local_login_failed") from None


def main(argv=None):
    parser = auth._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--name", choices=_USERS, required=True)
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    try:
        login(args.runtime, args.name, replace=args.replace)
    except Blocked as exc:
        print(json.dumps(dict(status="blocked", reason=str(exc))))
        return 1
    print(json.dumps(dict(status="session_verified", name=args.name)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
