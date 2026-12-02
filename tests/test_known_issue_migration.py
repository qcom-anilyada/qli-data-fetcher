"""The one DDL this tool can issue, and what happens when it is withheld.

Live `test_result` holds 1.3M rows, so `ALTER TABLE ... ADD known_issue_url` is
a deliberate act. These tests cover the MySQL preflight with a scripted
connection -- no server needed, because what is being asserted is which
statements the preflight sends.
"""

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from qli_data_fetcher.storage import CORE_MYSQL_TABLES, TRACKING_TABLES, Store

from tests.helpers import settings_for, workflow_data

LIVE_TEST_RESULT = {"id", "distro_table_id", "test_name", "target_id", "result",
                    "lava_job_id", "lava_suite_id", "lava_test_id", "lava_url"}


class FakeCursor:
    def __init__(self, columns: set):
        self.columns = set(columns)
        self.statements: list = []
        self._rows: list = []

    def execute(self, sql: str, params=None) -> None:
        self.statements.append(sql)
        head = sql.strip().casefold()
        if head.startswith("show tables"):
            self._rows = [{"Tables_in_apt_qli": name}
                          for name in sorted(CORE_MYSQL_TABLES | TRACKING_TABLES)]
        elif head.startswith("show columns"):
            self._rows = [{"Field": name} for name in sorted(self.columns)]
        elif head.startswith("alter table"):
            self.columns.add("known_issue_url")
            self._rows = []
        else:
            self._rows = []

    def fetchall(self) -> list:
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        pass


class FakeConnection:
    """One cursor for the whole connection, so statements accumulate in order."""

    def __init__(self, columns: set):
        self.cur = FakeCursor(columns)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cur

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        pass


class MysqlPreflightTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(settings_for(Path("unused.sqlite3")), mysql_host="db.internal",
                                mysql_user="qli", mysql_password="secret")

    def preflight(self, columns: set, allow_migration: bool):
        store = Store("mysql", self.settings)
        conn = FakeConnection(columns)
        with patch.object(Store, "connect", lambda self, autocommit=False: conn):
            info = store.ensure_schema(allow_migration=allow_migration)
        alters = [sql for sql in conn.cur.statements if sql.strip().casefold().startswith("alter")]
        return store, info, alters

    def test_without_the_flag_the_column_is_skipped_and_no_ddl_is_sent(self):
        store, info, alters = self.preflight(LIVE_TEST_RESULT, allow_migration=False)
        self.assertEqual(info["known_issue_url"], "absent - column skipped")
        self.assertFalse(store.has_known_issue_url)
        self.assertEqual(alters, [])
        # A missing optional column must not cost the run its tracking either.
        self.assertEqual(info["tracking_tables"], ["sync_log", "sync_progress"])

    def test_with_the_flag_the_alter_is_issued_exactly_once(self):
        store, info, alters = self.preflight(LIVE_TEST_RESULT, allow_migration=True)
        self.assertEqual(info["known_issue_url"], "added")
        self.assertTrue(store.has_known_issue_url)
        self.assertEqual(len(alters), 1)
        self.assertIn("ADD COLUMN known_issue_url", alters[0])

    def test_a_destination_that_already_has_the_column_is_left_alone(self):
        store, info, alters = self.preflight(LIVE_TEST_RESULT | {"known_issue_url"},
                                             allow_migration=True)
        self.assertEqual(info["known_issue_url"], "present")
        self.assertTrue(store.has_known_issue_url)
        self.assertEqual(alters, [])

    def test_a_missing_tracking_table_is_reported_not_raised(self):
        store = Store("mysql", self.settings)
        conn = FakeConnection(LIVE_TEST_RESULT)

        def tables_without_sync_progress(store_self, cur):
            cur.execute("SHOW TABLES")
            return CORE_MYSQL_TABLES | {"sync_log"}

        with patch.object(Store, "connect", lambda self, autocommit=False: conn), \
                patch.object(Store, "_table_names", tables_without_sync_progress):
            info = store.ensure_schema()
        self.assertEqual(info["tracking_tables"], ["sync_log"])
        self.assertEqual(info["tracking_tables_missing"], ["sync_progress"])


class SkippedColumnWriteTests(unittest.TestCase):
    """The column is dropped from the statement, not the row."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stage.sqlite3"
        self.store = Store("sqlite", settings_for(self.db_path))
        self.store.ensure_schema()

    def tearDown(self):
        self.temp.cleanup()

    def test_the_insert_omits_the_column_and_every_other_value_still_lands(self):
        statements: list = []
        real_many = Store._many

        def record(store_self, cur, sql, rows):
            statements.append(sql)
            return real_many(store_self, cur, sql, rows)

        self.store.has_known_issue_url = False
        with patch.object(Store, "_many", record):
            self.store.persist_workflow(workflow_data(901, 951, 9901))

        inserts = [sql for sql in statements if "INSERT INTO test_result" in sql]
        self.assertEqual(len(inserts), 1)
        self.assertNotIn("known_issue_url", inserts[0])

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT tr.test_name, tr.result, tr.lava_job_id, tr.known_issue_url "
            "FROM test_result tr JOIN distro_table dt ON dt.id=tr.distro_table_id "
            "WHERE dt.run_id=901").fetchone()
        conn.close()
        self.assertEqual((row["test_name"], row["result"], row["lava_job_id"]),
                         ("boot", "pass", 9901))
        self.assertIsNone(row["known_issue_url"])

    def test_the_column_is_written_when_the_destination_has_it(self):
        self.store.persist_workflow(workflow_data(902, 952, 9902))
        conn = sqlite3.connect(self.db_path)
        value = conn.execute(
            "SELECT tr.known_issue_url FROM test_result tr "
            "JOIN distro_table dt ON dt.id=tr.distro_table_id WHERE dt.run_id=902").fetchone()[0]
        conn.close()
        self.assertEqual(value, "https://issues.example/known/1")


if __name__ == "__main__":
    unittest.main()
