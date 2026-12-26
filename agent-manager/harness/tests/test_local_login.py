"""Offline Dex 2.46 and pachctl 2.12.2 protocol fixtures. No network or binaries."""

from email.message import Message
from html import escape
import io
import json
import os
from pathlib import Path
import ssl
import stat
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from pach_harness import local_login as login


QUERY = dict(client_id="pam-pachd", response_type="code", redirect_uri=login._CALLBACK,
             state="s" * 31, nonce="n" * 31, scope="email openid profile groups")
START = login._BROWSER + "/dex/auth?" + urlencode(QUERY)
LOCAL = login._ISSUER + "/dex/auth/local?" + urlencode(QUERY)
FORM_URL = "/dex/auth/local/login?back=&state=fixture"
CONTINUE = "/dex/auth?req=fixture&hmac=step"
CONSENT = "/dex/approval?req=fixture&hmac=consent"
CALLBACK = login._CALLBACK + "?code=fixture&state=" + QUERY["state"]
PASSWORD_FORM = ('<form method="post" action="' + escape(FORM_URL) + '">'
                 '<input name="login"/><input name="password" type="password"/></form>')
CONSENT_FORM = ('<form method="post"><input name="req" value="fixture">'
                '<input name="approval" value="approve"></form>'
                '<form method="post"><input name="approval" value="rejected"></form>')
PROFILE = dict(email="reviewer@pam.local", password="synthetic-only")


class Response(io.BytesIO):
    def __init__(self, content="", *, redirect=None, cookie=None):
        super().__init__(content.encode())
        self.headers = Message()
        self.status = 200
        if redirect:
            self.status = 303
            self.headers["Location"] = redirect
        if cookie:
            self.headers["Set-Cookie"] = cookie

    def info(self):
        return self.headers


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.dex = self.enterContext(patch.object(login, "HTTPSConnection"))
        self.pachd = self.enterContext(patch.object(login, "HTTPConnection"))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.responses = self.sequence()
        self.pachd.return_value.getresponse.return_value = Response(
            "You are now logged in. Go back to the terminal to use Pachyderm!")

    def sequence(self):
        return [
            Response(redirect=LOCAL, cookie="fixture=local; Secure; Path=/dex; HttpOnly"),
            Response(redirect=FORM_URL), Response(PASSWORD_FORM), Response(redirect=CONTINUE),
            Response(redirect=CONSENT), Response(CONSENT_FORM), Response(redirect=CONTINUE),
            Response(redirect=CALLBACK),
        ]

    def run_browser(self):
        self.dex.return_value.getresponse.side_effect = self.responses
        login._browser(START, self.context, PROFILE)

    def test_local_flow_preserves_dex_cookie_and_sends_no_credentials_to_callback(self):
        self.run_browser()
        for call in self.dex.call_args_list:
            self.assertEqual(call.args, ("127.0.0.1", 15556))
            self.assertIs(call.kwargs["context"], self.context)
        requests = self.dex.return_value.request.call_args_list
        self.assertEqual(len(requests), 8)
        self.assertEqual(requests[3].args, ("POST", FORM_URL))
        self.assertEqual(requests[3].kwargs["body"], b"login=reviewer%40pam.local&password=synthetic-only")
        self.assertEqual(requests[3].kwargs["headers"]["Cookie"], "fixture=local")
        self.assertEqual(requests[6].kwargs["body"], b"req=fixture&approval=approve")
        self.assertEqual([r.args[0] for r in requests].count("POST"), 2)
        self.pachd.assert_called_once_with("127.0.0.1", 30657, timeout=15)
        self.pachd.return_value.request.assert_called_once_with(
            "GET", "/authorization-code/callback?code=fixture&state=" + QUERY["state"])

    def test_consent_can_be_skipped(self):
        self.responses = self.responses[:4] + [Response(redirect=CALLBACK)]
        self.run_browser()
        self.assertEqual(self.dex.return_value.request.call_count, 5)
        self.pachd.assert_called_once()

    def test_untrusted_authorization_arguments_and_issuer_block_before_network(self):
        for change in (dict(client_id="other"), dict(redirect_uri=login._CALLBACK + "/other"),
                       dict(scope="openid email offline_access"), dict(nonce=QUERY["state"]),
                       dict(response_type="token")):
            url = login._BROWSER + "/dex/auth?" + urlencode(QUERY | change)
            with self.assertRaises(login.Blocked):
                login._browser(url, self.context, PROFILE)
        for url in (START.replace("https:", "http:"), START + "&client_id=other",
                    START.replace("15556", "15556@other.invalid")):
            with self.assertRaises(login.Blocked):
                login._browser(url, self.context, PROFILE)
        self.dex.assert_not_called()

    def test_never_post_to_unexpected_form_or_connector(self):
        for index, bad in (
                (0, Response(redirect=LOCAL.replace("pam-dex.", "example."))),
                (0, Response(redirect=LOCAL.replace("pam-pachd", "other"))),
                (1, Response(redirect="//other.invalid" + FORM_URL)),
                (2, Response(PASSWORD_FORM.replace("/dex/", "https://example.invalid/dex/"))),
                (2, Response(PASSWORD_FORM.replace("fixture", "substitute")))):
            self.responses[index] = bad
            with self.assertRaises(login.Blocked):
                self.run_browser()
            self.assertFalse(any(c.args[0] == "POST" for c in self.dex.return_value.request.call_args_list))
            self.responses = self.sequence()

    def test_wrong_state_and_redirects_never_reach_pachd(self):
        for bad in (CALLBACK + "&state=other", CALLBACK.replace(QUERY["state"], "wrong"),
                    CALLBACK.replace("30657", "9999"), CALLBACK + "#fragment", CONTINUE + "&extra=x"):
            with self.assertRaises(login.Blocked):
                login._callback(bad, QUERY["state"])
        self.pachd.assert_not_called()

    def test_login_url_read_from_split_stdout_without_echo(self):
        r, w = os.pipe()
        with os.fdopen(r, "rb") as reader, os.fdopen(w, "wb") as writer:
            writer.write(("Paste the following URL into a browser:\n\n" + START + "\n\n").encode())
            writer.flush()
            self.assertEqual(login._login_url(reader), START)


class ProcessTests(unittest.TestCase):
    def test_pachctl_env_is_isolated_and_failed_process_reaped(self):
        home = Path("/synthetic")
        proc = MagicMock()
        proc.__enter__.return_value = proc
        proc.poll.return_value = None
        config = home / "config"
        with (patch.object(login.subprocess, "Popen", return_value=proc) as popen,
              patch.object(login, "_login_url", side_effect=login.Blocked("login_url_missing")),
              self.assertRaises(login.Blocked)):
            login._exchange(home / "bin/pachctl", config, None, PROFILE)
        self.assertEqual(popen.call_args.kwargs["env"], dict(
            HOME=str(home), TMPDIR=str(home), PACH_CONFIG=str(config)))
        self.assertEqual(popen.call_args.args[0][1:], ["--no-color", "auth", "login", "--no-browser"])
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()


class HostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.native = self.root / "native"
        self.oidc = self.native / "oidc"
        self.native.mkdir(mode=0o700)
        self.oidc.mkdir(mode=0o700)
        self.pin = dict(namespace=login.SCOPE, id="a" * 32, deployment_id="b" * 32)
        login._write(self.native / "cluster.json", self.pin)
        login._write(self.oidc / "reviewer.json", PROFILE)
        (self.oidc / "ca.crt").write_text("fixture")
        self.destination = self.native / "reviewer-session.json"
        self.enterContext(patch.object(login, "PilotCluster"))
        self.ssl = self.enterContext(patch.object(login.ssl, "SSLContext"))
        self.read = self.enterContext(patch.object(login.auth, "_read", side_effect=self.pach))
        self.exchange = self.enterContext(patch.object(login, "_exchange", side_effect=self.authorize))
        self.old, self.new = "1" * 32, "2" * 32

    def pach(self, cli, *args, token=None):
        if args == ("inspect", "cluster", "--raw"):
            return json.dumps(self.pin)
        self.assertEqual(args, ("auth", "whoami"))
        if token:
            self.assertIn(token, (self.old, self.new))
            return 'You are "user:reviewer@pam.local"\nsession expires: 01 Jan 60 00:00 UTC\n'

    def authorize(self, cli, config, context, credentials):
        self.assertEqual(login._private(config), login._config(self.pin["deployment_id"]))
        self.assertEqual(credentials, PROFILE)
        config.write_text(json.dumps(login._config(self.pin["deployment_id"], self.new)))

    def test_only_verified_minimal_private_config_is_published(self):
        self.assertEqual(login.login(self.root, "reviewer"), self.destination)
        self.assertEqual(login._private(self.destination), login._config(self.pin["deployment_id"], self.new))
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o600)
        self.assertEqual(set(os.listdir(self.native)), {"cluster.json", "oidc", self.destination.name})
        self.ssl.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.ssl.return_value.load_verify_locations.assert_called_once_with(cafile=self.oidc / "ca.crt")

    def test_replacement_requires_explicit_opt_in_and_same_user_before_and_after(self):
        old = login._config(self.pin["deployment_id"], self.old)
        login._write(self.destination, old)
        with self.assertRaisesRegex(login.Blocked, "session_exists"):
            login.login(self.root, "reviewer")
        self.exchange.assert_not_called()
        self.destination.chmod(0o644)
        with self.assertRaisesRegex(login.Blocked, "unsafe_session"):
            login.login(self.root, "reviewer", replace=True)
        self.destination.chmod(0o600)
        for wrong in (self.old, self.new):
            def whoami(cli, *args, token=None):
                return 'You are "pach:root"\n' if token == wrong else self.pach(cli, *args, token=token)
            self.read.side_effect = whoami
            with self.assertRaisesRegex(login.Blocked, "wrong_session_principal"):
                login.login(self.root, "reviewer", replace=True)
            self.assertEqual(login._private(self.destination), old)
        self.read.side_effect = self.pach
        login.login(self.root, "reviewer", replace=True)
        self.assertEqual(login._private(self.destination), login._config(self.pin["deployment_id"], self.new))

    def test_cluster_pin_profile_and_caller_fail_before_login(self):
        with self.assertRaises(login.Blocked):
            login.login(self.root, "../peer")
        self.pin["id"] = "other"
        with self.assertRaisesRegex(login.Blocked, "cluster_mismatch"):
            login.login(self.root, "reviewer")
        self.pin["id"] = "a" * 32
        (self.oidc / "reviewer.json").chmod(0o644)
        with self.assertRaisesRegex(login.Blocked, "unsafe_operator_file"):
            login.login(self.root, "reviewer")
        self.exchange.assert_not_called()

    def test_cli_failure_is_redacted_and_keeps_no_partial_session(self):
        self.exchange.side_effect = ValueError(PROFILE["password"])
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(login.main(["--runtime", str(self.root), "--name", "reviewer"]), 1)
        self.assertEqual(json.loads(output.getvalue()), dict(status="blocked", reason="local_login_failed"))
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.native.glob(".login-*")))
