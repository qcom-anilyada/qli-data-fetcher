import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from qli_data_fetcher import synctrack
from qli_data_fetcher.cli import parser
from qli_data_fetcher.models import Cell, JobData, SuiteData
from qli_data_fetcher.pipeline import _outcome, execute
from qli_data_fetcher.runlog import RunOutput
from qli_data_fetcher.storage import Store, StoreError
from qli_data_fetcher.synctrack import resolve_mode, tracker_for

from tests.helpers import settings_for


def rows(path: Path, table: str) -> list:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM %s" % table).fetchall()]
    finally:
        conn.close()


class ModeRoutingTests(unittest.TestCase):
    def test_explicit_modes_are_taken_as_given(self):
        for value in ("manual", "scheduled", "off"):
            with self.subTest(value=value):
                self.assertEqual(resolve_mode(value), value)

    def test_auto_is_manual_outside_github_actions(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_mode("auto"), "manual")
            self.assertEqual(resolve_mode(None), "manual")

    def test_auto_is_scheduled_inside_github_actions(self):
        # A CLI backfill must never move sync_log: the live scheduler derives
        # its next window from MAX(sync_log.date_to) - 1 day.
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=True):
            self.assertEqual(resolve_mode("auto"), "scheduled")
            self.assertEqual(resolve_mode("manual"), "manual")

    def test_each_mode_maps_to_its_own_table(self):
        self.assertEqual(synctrack.TABLE_FOR_MODE["manual"], "sync_progress")
        self.assertEqual(synctrack.TABLE_FOR_MODE["scheduled"], "sync_log")


class TrackerWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stage.sqlite3"
        self.store = Store("sqlite", settings_for(self.db_path))
        self.store.ensure_schema()

    def tearDown(self):
        self.temp.cleanup()

    def test_a_manual_run_writes_one_sync_progress_row_and_finishes_at_100(self):
        tracker = tracker_for(self.store, "manual", triggered_by="tester")
        tracker.start("2026-11-23", "2026-11-23", total_steps=4)
        tracker.step("N5_parallel_LAVA_XMLRPC_enrichment", 301)

        mid = rows(self.db_path, "sync_progress")[0]
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["current_step"], "N5")
        self.assertEqual(mid["step_detail"], "N5_parallel_LAVA_XMLRPC_enrichment run=301")
        # Only finish() may claim 100, so a polled row never reads complete
        # while the run is still going.
        self.assertEqual(mid["progress_pct"], 25)

        tracker.finish("ok", {"runs_synced": 2, "prs_synced": 2, "tables_synced": 7})
        done = rows(self.db_path, "sync_progress")
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "completed")
        self.assertEqual(done[0]["progress_pct"], 100)
        self.assertEqual(done[0]["sync_type"], "manual")
        self.assertEqual(done[0]["triggered_by"], "tester")
        self.assertIn("2 runs", done[0]["step_detail"])
        self.assertIsNone(done[0]["error_msg"])
        self.assertTrue(str(done[0]["finished_at"]).endswith("+05:30"))
        # A manual run must leave the scheduler's table alone.
        self.assertEqual(rows(self.db_path, "sync_log"), [])

    def test_a_scheduled_run_writes_sync_log_with_all_four_counters(self):
        tracker = tracker_for(self.store, "scheduled")
        tracker.start("2026-11-23", "2026-11-24", total_steps=4)
        tracker.step("N1_select_workflows")
        tracker.finish("ok", {"runs_synced": 3, "prs_synced": 2,
                              "tables_synced": 11, "jobs_triaged": 0})

        log = rows(self.db_path, "sync_log")
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["status"], "success")
        self.assertEqual((log[0]["runs_synced"], log[0]["prs_synced"],
                          log[0]["tables_synced"], log[0]["jobs_triaged"]), (3, 2, 11, 0))
        self.assertEqual((log[0]["date_from"], log[0]["date_to"]), ("2026-11-23", "2026-11-24"))
        self.assertTrue(str(log[0]["started_at"]).endswith("+05:30"))
        self.assertEqual(rows(self.db_path, "sync_progress"), [])

    def test_the_error_path_records_status_and_message(self):
        for mode, table, status in (("manual", "sync_progress", "error"),
                                    ("scheduled", "sync_log", "error")):
            with self.subTest(mode=mode):
                tracker = tracker_for(self.store, mode)
                tracker.start("2026-11-23", "2026-11-23", total_steps=4)
                tracker.finish("error", {"runs_synced": 1}, "RuntimeError: upstream refused")
                row = rows(self.db_path, table)[-1]
                self.assertEqual(row["status"], status)
                self.assertEqual(row["error_msg"], "RuntimeError: upstream refused")
                self.assertIsNotNone(row["finished_at"])

    def test_dates_are_backfilled_once_the_window_is_known(self):
        # --workflow-id supplies no range; it is only known after the fetch.
        tracker = tracker_for(self.store, "manual")
        tracker.start(None, None, total_steps=4)
        tracker.dates("2026-11-12", "2026-11-12")
        tracker.finish("ok", {})
        row = rows(self.db_path, "sync_progress")[0]
        self.assertEqual((row["date_from"], row["date_to"]), ("2026-11-12", "2026-11-12"))

    def test_off_writes_nothing_at_all(self):
        tracker = tracker_for(self.store, "off")
        tracker.start("2026-11-23", "2026-11-23", total_steps=4)
        tracker.step("N1_select_workflows")
        tracker.finish("ok", {"runs_synced": 9})
        self.assertFalse(tracker.enabled)
        self.assertEqual(rows(self.db_path, "sync_progress"), [])
        self.assertEqual(rows(self.db_path, "sync_log"), [])

    def test_a_missing_tracking_table_disables_tracking_without_raising(self):
        self.store.tracking_tables = {"sync_log"}
        tracker = tracker_for(self.store, "manual")
        self.assertFalse(tracker.enabled)
        tracker.start("2026-11-23", "2026-11-23")
        self.assertEqual(rows(self.db_path, "sync_progress"), [])

    def test_a_dead_destination_logs_once_and_keeps_going(self):
        broken = Mock(spec=Store)
        broken.backend = "sqlite"
        broken.ph = "?"
        broken.tracking_tables = {"sync_progress"}
        broken.connect.side_effect = StoreError("connection refused")
        logger = Mock()

        tracker = tracker_for(broken, "manual", logger)
        tracker.start("2026-11-23", "2026-11-23", total_steps=4)
        tracker.step("N1_select_workflows")
        tracker.dates("2026-11-23", "2026-11-23")
        tracker.finish("ok", {"runs_synced": 1})

        self.assertFalse(tracker.enabled)
        self.assertIsNone(tracker.sync_id)
        # One warning, not one per step.
        self.assertEqual(logger.warning.call_count, 1)

    def test_an_unknown_mode_is_refused_rather_than_guessed(self):
        logger = Mock()
        tracker = tracker_for(self.store, "whatever", logger)
        self.assertFalse(tracker.enabled)
        self.assertEqual(logger.warning.call_count, 1)

    def test_the_node_ordinal_is_all_that_fits_in_current_step(self):
        # current_step is varchar(10) in the live schema.
        self.assertEqual(synctrack._ordinal("N8_block_write_for_missing_LAVA_job_data"), "N8")
        self.assertEqual(synctrack._ordinal("N10_something"), "N10")
        self.assertLessEqual(len(synctrack._ordinal("no_ordinal_at_all_here")),
                             synctrack.STEP_WIDTH)


class OutcomeTests(unittest.TestCase):
    """Which tallies make a tracking row say `error`."""

    def outcome(self, synced: int, failed: int, unmapped: int) -> tuple:
        counters = {"runs_synced": synced, "prs_synced": synced, "tables_synced": synced * 4}
        return _outcome(counters, failed, unmapped)

    def test_a_clean_sync_is_ok(self):
        status, _, error, detail = self.outcome(3, 0, 0)
        self.assertEqual(status, "ok")
        self.assertIsNone(error)
        self.assertEqual(detail, "Sync complete - 3 runs, 3 PRs, 12 distro tables")

    def test_unmappable_runs_do_not_fail_a_sync_that_ingested_something(self):
        # A normal day: most selected runs have no PR association at all.
        status, _, error, detail = self.outcome(23, 55, 54)
        self.assertEqual(status, "ok")
        self.assertIsNone(error)
        self.assertIn("54 run(s) skipped: no PR association", str(detail))
        self.assertIn("1 workflow(s) failed", str(detail))

    def test_failures_with_nothing_ingested_are_an_error(self):
        status, _, error, detail = self.outcome(0, 4, 0)
        self.assertEqual(status, "error")
        self.assertIn("4 workflow(s) failed", str(error))
        self.assertIsNone(detail)

    def test_an_empty_window_is_not_a_failure(self):
        status, _, error, _ = self.outcome(0, 0, 0)
        self.assertEqual(status, "ok")
        self.assertIsNone(error)


def ingest_fixture(run_id: int, pr_number: int, job_id: int):
    """GitHub/LAVA doubles for one clean workflow, as in test_pipeline_sqlite."""
    run = {"id": run_id,
           "path": "qualcomm-linux/meta-qcom/.github/workflows/test-pr.yml@refs/heads/master",
           "_workflow_file": "test-pr.yml", "created_at": "2026-11-12T01:00:00Z",
           "run_started_at": "2026-11-12T01:00:00Z", "updated_at": "2026-11-12T01:05:00Z",
           "conclusion": "success"}
    pr = {"number": pr_number, "title": "feature", "user": {"login": "author"},
          "html_url": "https://github.com/qualcomm-linux/meta-qcom/pull/%d" % pr_number,
          "state": "closed", "base": {"ref": "master"},
          "created_at": "2026-11-01T00:00:00Z", "merged_at": None}
    cell = Cell(test_name="boot", target="device-A", result="pass",
                lava_job_id=job_id, lava_suite_id=job_id + 1, lava_test_id=job_id + 2,
                lava_url="https://lava.infra.foundries.io/results/testcase/%d" % (job_id + 2))
    table = {"distro": "qcom-distro", "source": "fixture", "artifact_id": 1,
             "summary_line": "Pass: 1 Fail: 0 Total: 1", "devices": ["device-A"],
             "cells": [cell], "all_jobs": []}
    github = Mock()
    github.run_by_id.return_value = run
    github.resolve_prs.return_value = {run_id: pr}
    github.summaries_for_run.return_value = [table]
    lava = Mock()
    lava.fetch_job.return_value = JobData(
        job_id=job_id, device="device-A", device_type="type-A", worker="worker-A",
        status="complete", duration_seconds=60, created_at="2026-11-12T01:00:00Z",
        started_at="2026-11-12T01:01:00Z",
        suites=[SuiteData(suite_id=job_id + 1, raw_name="1_boot", name="boot",
                          cases=[{"name": "boot", "result": "pass"}])],
        testcase_index=[{"name": "boot", "lava_test_id": job_id + 2,
                         "lava_suite_id": job_id + 1, "suite_name": "boot"}],
    )
    lava.fetch_log.return_value = "boot log text"
    return github, lava


class PipelineTrackingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "staging.sqlite3"
        self.settings = replace(settings_for(self.db_path), github_token="test-token",
                                lava_username="lava-user", lava_token="lava-token")

    def tearDown(self):
        self.temp.cleanup()

    def count(self, table: str) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0])
        finally:
            conn.close()

    def run_ingest(self, run_id: int, tracking: str) -> int:
        return self.run_tracked(run_id, tracking)[0]

    def run_tracked(self, run_id: int, tracking: str) -> tuple:
        """Ingest one workflow; return the exit code and the node records."""
        github, lava = ingest_fixture(run_id, 700 + run_id, 6000 + run_id)
        args = parser().parse_args([
            "--mode", "ingest", "--backend", "sqlite", "--workflow-id", str(run_id),
            "--sync-tracking", tracking, "--output-dir", str(self.root / "output"),
        ])
        output = RunOutput(self.root / "output")
        try:
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github), \
                    patch("qli_data_fetcher.pipeline.LavaClient", return_value=lava):
                code = execute(args, self.settings, output)
            nodes = [(node["node"], node.get("status")) for node in output.manifest["nodes"]]
            return code, nodes
        finally:
            output.close()

    def test_a_manual_cli_ingest_leaves_one_completed_sync_progress_row(self):
        self.assertEqual(self.run_ingest(401, "manual"), 0)
        progress = rows(self.db_path, "sync_progress")
        self.assertEqual(len(progress), 1)
        self.assertEqual(progress[0]["status"], "completed")
        self.assertEqual(progress[0]["progress_pct"], 100)
        self.assertEqual(progress[0]["sync_type"], "manual")
        self.assertEqual((progress[0]["date_from"], progress[0]["date_to"]),
                         ("2026-11-12", "2026-11-12"))
        self.assertIn("1 runs", progress[0]["step_detail"])
        self.assertEqual(rows(self.db_path, "sync_log"), [])

    def test_a_scheduled_ingest_leaves_one_sync_log_row_with_counters(self):
        self.assertEqual(self.run_ingest(402, "scheduled"), 0)
        log = rows(self.db_path, "sync_log")
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["status"], "success")
        self.assertEqual((log[0]["runs_synced"], log[0]["prs_synced"],
                          log[0]["tables_synced"]), (1, 1, 1))
        self.assertEqual(rows(self.db_path, "sync_progress"), [])

    def test_tracking_off_writes_to_neither_table(self):
        self.assertEqual(self.run_ingest(403, "off"), 0)
        self.assertEqual(rows(self.db_path, "sync_progress"), [])
        self.assertEqual(rows(self.db_path, "sync_log"), [])

    def test_a_broken_tracker_changes_neither_the_result_nor_any_node(self):
        # The tracker opens its own autocommit connection; refusing exactly that
        # one models a tracking table the destination will not accept writes to,
        # while leaving the ingest's own connection working.
        real_connect = Store.connect

        def refuse_tracking(store_self, autocommit: bool = False, **kwargs):
            if autocommit:
                raise StoreError("tracking destination is gone")
            return real_connect(store_self, autocommit=autocommit, **kwargs)

        baseline_code, baseline_nodes = self.run_tracked(404, "off")
        baseline_results = self.count("test_result")

        with patch.object(Store, "connect", refuse_tracking):
            code, nodes = self.run_tracked(405, "manual")

        self.assertEqual(code, baseline_code)
        self.assertEqual([name for name, _ in nodes], [name for name, _ in baseline_nodes])
        self.assertEqual({status for _, status in nodes}, {"ok"})
        # The tracked run's data landed in full, same shape as the untracked one.
        self.assertEqual(self.count("test_result"), baseline_results * 2)
        self.assertEqual(self.count("sync_progress"), 0)


if __name__ == "__main__":
    unittest.main()
