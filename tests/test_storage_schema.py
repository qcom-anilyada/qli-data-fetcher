import sqlite3
import tempfile
import unittest
from pathlib import Path

from qli_data_fetcher.storage import Store

from tests.helpers import settings_for

# The live apt_qli definitions, read off MySQL 8.0.46. Staging must match them
# column for column, or a row the fetcher writes locally is not the row the
# dashboard would read in production.
LIVE_SYNC_LOG = {
    "id", "started_at", "finished_at", "status", "date_from", "date_to",
    "runs_synced", "prs_synced", "tables_synced", "jobs_triaged", "error_msg",
}
LIVE_SYNC_PROGRESS = {
    "id", "sync_type", "date_from", "date_to", "status", "current_step",
    "step_detail", "progress_pct", "triggered_by", "started_at", "finished_at",
    "error_msg",
}


def columns(path: Path, table: str) -> set:
    conn = sqlite3.connect(path)
    try:
        return {str(row[1]) for row in conn.execute("pragma table_info(%s)" % table).fetchall()}
    finally:
        conn.close()


class TrackingSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stage.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def store(self) -> Store:
        store = Store("sqlite", settings_for(self.db_path))
        store.ensure_schema()
        return store

    def test_both_tracking_tables_match_the_live_column_set(self):
        self.store()
        self.assertEqual(columns(self.db_path, "sync_log"), LIVE_SYNC_LOG)
        self.assertEqual(columns(self.db_path, "sync_progress"), LIVE_SYNC_PROGRESS)

    def test_an_older_six_column_sync_log_is_upgraded_in_place(self):
        # CREATE TABLE IF NOT EXISTS would leave an existing staging table at
        # its original columns, so the counters are topped up separately rather
        # than requiring the staging database to be dropped.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE sync_log (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, "
            "finished_at TEXT, date_from TEXT, date_to TEXT, error_msg TEXT)")
        conn.execute("INSERT INTO sync_log (date_from) VALUES ('2026-01-01')")
        conn.commit()
        conn.close()

        self.store()

        self.assertEqual(columns(self.db_path, "sync_log"), LIVE_SYNC_LOG)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sync_log").fetchone()
        conn.close()
        # The pre-existing row survives and picks up the new defaults.
        self.assertEqual(row["date_from"], "2026-01-01")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["runs_synced"], 0)

    def test_the_sqlite_store_reports_both_tracking_tables(self):
        info = self.store().ensure_schema()
        self.assertEqual(info["backend"], "sqlite")
        self.assertEqual(info["tracking_tables"], ["sync_log", "sync_progress"])
        self.assertNotIn("tracking_tables_missing", info)

    def test_ensure_schema_is_idempotent(self):
        store = self.store()
        store.ensure_schema()
        store.ensure_schema()
        self.assertEqual(columns(self.db_path, "sync_log"), LIVE_SYNC_LOG)


if __name__ == "__main__":
    unittest.main()
