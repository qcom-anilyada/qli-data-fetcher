import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from qli_data_fetcher.storage import Store, _duration, _ist

from tests.helpers import settings_for, workflow_data


class IstFormatTests(unittest.TestCase):
    def test_a_utc_instant_becomes_the_canonical_ist_string(self):
        self.assertEqual(_ist("2026-11-30T18:25:39Z"), "2026-11-30T23:55:39+05:30")
        self.assertEqual(_ist("2026-11-30T18:25:39+00:00"), "2026-11-30T23:55:39+05:30")

    def test_the_result_parses_back_as_an_aware_datetime(self):
        # The old space-separated form parsed as naive, which raised TypeError
        # the first time it met an aware value anywhere downstream.
        parsed = datetime.fromisoformat(str(_ist("2026-11-30T18:25:39Z")))
        offset = parsed.utcoffset()
        self.assertIsNotNone(offset)
        self.assertEqual(offset.total_seconds(), 5.5 * 3600)

    def test_conversion_is_idempotent(self):
        # The dashboard's to_ist_str skips conversion only when the value
        # contains "+05:30"; an offset-less value is shifted a second time.
        # Carrying the offset is what makes a re-read safe.
        once = _ist("2026-11-30T18:25:39Z")
        self.assertIn("+05:30", str(once))
        self.assertEqual(_ist(once), once)

    def test_blank_and_unparseable_values_are_passed_through(self):
        self.assertIsNone(_ist(None))
        self.assertIsNone(_ist(""))
        self.assertEqual(_ist("not a date"), "not a date")


class DurationTests(unittest.TestCase):
    def test_a_concluded_run_gets_its_elapsed_seconds(self):
        self.assertEqual(
            _duration("2026-11-01T00:00:00Z", "2026-11-01T00:01:00Z", "success"), 60)

    def test_an_unfinished_run_has_no_duration(self):
        # updated_at keeps moving while a run is in flight, so any number
        # computed from it is wrong the moment it is stored.
        self.assertIsNone(_duration("2026-11-01T00:00:00Z", "2026-11-01T00:01:00Z", None))
        self.assertIsNone(_duration("2026-11-01T00:00:00Z", "2026-11-01T00:01:00Z", ""))

    def test_missing_endpoints_and_clock_skew(self):
        self.assertIsNone(_duration(None, "2026-11-01T00:01:00Z", "success"))
        self.assertIsNone(_duration("2026-11-01T00:00:00Z", None, "success"))
        self.assertEqual(
            _duration("2026-11-01T00:01:00Z", "2026-11-01T00:00:00Z", "success"), 0)


class StoredTimestampTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stage.sqlite3"
        self.store = Store("sqlite", settings_for(self.db_path))
        self.store.ensure_schema()

    def tearDown(self):
        self.temp.cleanup()

    def test_every_written_timestamp_carries_the_ist_offset(self):
        self.store.persist_workflow(workflow_data(701, 801, 9701))
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT created_at,run_started_at,updated_at,synced_at,duration_seconds "
            "FROM workflow_run WHERE run_id=701").fetchone()
        job = conn.execute("SELECT created_at,started_at FROM lava_job WHERE job_id=9701").fetchone()
        conn.close()
        for column in ("created_at", "run_started_at", "updated_at"):
            self.assertTrue(str(run[column]).endswith("+05:30"), column)
            self.assertIn("T", str(run[column]), column)
        for column in ("created_at", "started_at"):
            self.assertTrue(str(job[column]).endswith("+05:30"), column)
        self.assertEqual(run["duration_seconds"], 60)
        # The bookkeeping default must not sit 5h30m behind the rows it stamps:
        # SQLite's own CURRENT_TIMESTAMP is UTC, the MySQL destination is IST.
        self.assertTrue(str(run["synced_at"]).endswith("+05:30"))

    def test_an_unconcluded_run_stores_no_duration(self):
        data = workflow_data(702, 802, 9702)
        data.run["conclusion"] = None
        self.store.persist_workflow(data)
        conn = sqlite3.connect(self.db_path)
        value = conn.execute("SELECT duration_seconds FROM workflow_run WHERE run_id=702").fetchone()[0]
        conn.close()
        self.assertIsNone(value)


if __name__ == "__main__":
    unittest.main()
