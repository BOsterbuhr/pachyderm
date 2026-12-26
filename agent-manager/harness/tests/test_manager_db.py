"""Offline migration contract and opt-in disposable PostgreSQL integration."""

import os
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "core/migrations"
RUNNER = ROOT / "core/tests/manager-db.sh"


class ManagerDatabaseTests(unittest.TestCase):
    def test_migration_order_and_client_version(self):
        files = sorted(MIGRATIONS.glob("[0-9]*.sql"))
        self.assertEqual(files[0].name, "000_database.sql")
        versions = []
        for number, path in enumerate(files[1:], 1):
            sql = path.read_text()
            self.assertTrue(sql.rstrip().endswith("COMMIT;"))
            name = path.stem.split("_", 1)[1]
            self.assertEqual(path.stem, f"{number:03}_{name}")
            self.assertIn(f"INSERT INTO pam.migrations VALUES ({number}, '{name}');", sql)
            versions.append(f"{number}:{name}")
        startup = (MIGRATIONS / "startup.sql").read_text()
        self.assertIn(f"SELECT pam.startup({len(versions)});", startup)
        self.assertIn("ARRAY[" + ",".join(map(repr, versions)) + "]", files[-1].read_text())

    def test_runtime_functions_pin_search_path_and_recheck_tenant(self):
        sql = (MIGRATIONS / "002_delivery.sql").read_text()
        functions = re.findall(r"CREATE FUNCTION pam\.(\w+)\(.*?\$\$;(?:\n|$)", sql, re.S)
        self.assertEqual(functions, ["startup", "open_run", "enqueue", "lease",
                                     "begin_attempt", "finish_attempt"])
        for definition in sql.split("CREATE FUNCTION pam.")[1:]:
            body = definition.split("$$;", 1)[0]
            self.assertIn("SECURITY DEFINER SET search_path = pg_catalog, pg_temp", body)
            if not body.startswith("startup("):
                self.assertIn("tenant text := pam.startup(2);", body)

    def test_runner_rejects_external_target(self):
        subprocess.run(["bash", "-n", RUNNER], check=True)
        result = subprocess.run(["bash", RUNNER, "postgresql://example.invalid"],
                                env={"PATH": os.environ["PATH"]}, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"without arguments", result.stderr)

    @unittest.skipUnless(os.getenv("PAM_TEST_POSTGRES") == "1", "opt-in disposable PostgreSQL")
    def test_postgres(self):
        result = subprocess.run(["bash", RUNNER], check=True, stdout=subprocess.PIPE,
                                env={"PATH": os.environ["PATH"]}, timeout=120)
        self.assertIn(b"manager database verified", result.stdout.splitlines())
