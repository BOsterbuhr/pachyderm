import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pach_harness import dispatch_server, postgres_config


class Configuration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = self.root / "identity.json"
        self.policy.write_text(json.dumps(dict(schema=1, principals=[
            dict(tenant="pilot", project="test", role="manager", sha256="1"*64)])))
        self.env = dict(PAM_DISPATCH_BACKEND="postgres", PAM_IDENTITY_POLICY=str(self.policy),
                        PAM_TENANT="pilot", PAM_PROJECT="test", PAM_LEDGER_ID="c"*32,
                        PAM_LEDGER_INIT="0", PAM_PG_SOCKET="/socket", PAM_PG_USER="tenant_pilot")
        self.sqlite = self.enterContext(patch("pach_harness.dispatch_store.DispatchStore"))
        self.server = self.enterContext(patch.object(dispatch_server, "DispatchServer"))

    def tearDown(self):
        self.sqlite.assert_not_called()

    def test_opt_in_reopens_pinned_ledger_and_closes(self):
        with patch.dict(os.environ, self.env, clear=True), patch.object(postgres_config, "dispatch_store") as pg:
            dispatch_server.main()
            pg.assert_called_once_with(os.environ, {"1"*64: ("manager", "pilot", "test")},
                                       ledger_id="c"*32, initialize=False)
            self.server.assert_called_once_with(("0.0.0.0", 8443), pg.return_value,
                                                identity_policy=str(self.policy))
            pg.return_value.close.assert_called_once_with()

    def test_bad_settings_never_create_a_local_store(self):
        for change in (dict(PAM_DISPATCH_BACKEND="postgresql"), dict(PAM_DISPATCH_BACKEND="sqlite"),
                       dict(PAM_PG_SOCKET="localhost"), dict(PAM_PG_USER="-bad"),
                       dict(PAM_PROJECT="other"), dict(PGHOSTADDR="127.0.0.1")):
            with self.subTest(change=change), patch.dict(os.environ, self.env | change, clear=True):
                with self.assertRaises(ValueError):
                    dispatch_server.main()
        self.server.assert_not_called()

    def test_database_failure_never_falls_back(self):
        with patch.dict(os.environ, self.env, clear=True), patch.object(
                postgres_config, "dispatch_store", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                dispatch_server.main()
        self.server.assert_not_called()

    def test_bad_driver_rejected_before_delivery(self):
        directory = self.root / "pydb"
        directory.mkdir()
        (directory / next(iter(postgres_config._WHEELS))).write_bytes(b"wrong")
        cluster = Mock(project="pilot")
        with self.assertRaises(ValueError):
            postgres_config.deliver_driver(cluster, self.root)
        cluster.call.assert_not_called()
