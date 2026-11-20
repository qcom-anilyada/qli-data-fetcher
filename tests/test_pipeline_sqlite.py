import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from qli_data_fetcher.cli import parser
from qli_data_fetcher.models import Cell, JobData, SuiteData
from qli_data_fetcher.pipeline import execute
from qli_data_fetcher.runlog import RunOutput
from qli_data_fetcher.storage import Store

from tests.helpers import settings_for


class PipelineSQLiteTests(unittest.TestCase):
    def test_combined_export_and_ingest_records_full_trace_then_skips_existing_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings = replace(settings_for(root / "staging.sqlite3"), github_token="test-token",
                               lava_username="lava-user", lava_token="lava-token")
            run = {"id": 301, "path": "qualcomm-linux/meta-qcom/.github/workflows/test-pr.yml@refs/heads/master",
                   "_workflow_file": "test-pr.yml", "created_at": "2026-11-12T01:00:00Z",
                   "run_started_at": "2026-11-12T01:00:00Z", "updated_at": "2026-11-12T01:05:00Z",
                   "conclusion": "success"}
            pr = {"number": 701, "title": "feature", "user": {"login": "author"},
                  "html_url": "https://github.com/qualcomm-linux/meta-qcom/pull/701",
                  "state": "closed", "base": {"ref": "master"},
                  "created_at": "2026-11-01T00:00:00Z", "merged_at": None}
            cell = Cell(test_name="boot", target="device-A", result="pass",
                        lava_job_id=6001, lava_suite_id=6002, lava_test_id=6003,
                        lava_url="https://lava.infra.foundries.io/results/testcase/6003")
            table = {"distro": "qcom-distro", "source": "fixture", "artifact_id": 1,
                     "summary_line": "Pass: 1 Fail: 0 Total: 1", "devices": ["device-A"],
                     "cells": [cell], "all_jobs": []}
            github = Mock()
            github.run_by_id.return_value = run
            github.resolve_prs.return_value = {301: pr}
            github.summaries_for_run.return_value = [table]
            job = JobData(
                job_id=6001, device="device-A", device_type="type-A", worker="worker-A",
                status="complete", duration_seconds=60, created_at="2026-11-12T01:00:00Z",
                started_at="2026-11-12T01:01:00Z",
                suites=[SuiteData(suite_id=6002, raw_name="1_boot", name="boot",
                                  cases=[{"name": "boot", "result": "pass"}])],
                testcase_index=[{"name": "boot", "lava_test_id": 6003,
                                 "lava_suite_id": 6002, "suite_name": "boot"}],
            )
            lava = Mock()
            lava.fetch_job.return_value = job
            lava.fetch_log.return_value = "boot log text"
            args = parser().parse_args([
                "--mode", "ingest", "--export-json", "--backend", "sqlite",
                "--workflow-id", "301", "--output-dir", str(root / "output"),
            ])

            output = RunOutput(root / "output")
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github), \
                    patch("qli_data_fetcher.pipeline.LavaClient", return_value=lava):
                self.assertEqual(execute(args, settings, output), 0)
            output.close()

            json_path = next((root / "output").glob("*/workflow_301.json"))
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            node_names = [node["node"] for node in payload["nodes"]]
            self.assertIn("N7_export_JSON_if_requested", node_names)
            self.assertIn("N8_fetch_Qt_logs", node_names)
            self.assertIn("N9_write_workflow_transaction", node_names)
            self.assertEqual(payload["qt_logs"]["status"], "deferred in JSON mode")
            self.assertNotIn("boot log text", json_path.read_text(encoding="utf-8"))

            store = Store("sqlite", settings)
            self.assertTrue(store.has_run(301))
            self.assertEqual(store.pending_log_jobs([301]), {})
            conn = store.connect()
            self.assertEqual(conn.execute("SELECT worker FROM lava_job WHERE job_id=6001").fetchone()["worker"], "worker-A")
            conn.close()

            second_output = RunOutput(root / "output")
            no_auth_settings = replace(settings, github_token="")
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github) as github_factory:
                self.assertEqual(execute(args, no_auth_settings, second_output), 0)
            second_output.close()
            self.assertEqual(github.run_by_id.call_count, 1)
            github_factory.assert_not_called()
            self.assertTrue(any(event["status"] == "already_ingested"
                                for event in second_output.manifest["runs"]))

            bad_run = {**run, "id": 302}
            bad_pr = {**pr, "number": 702, "html_url": "https://github.com/qualcomm-linux/meta-qcom/pull/702"}
            failed_github = Mock()
            failed_github.run_by_id.return_value = bad_run
            failed_github.resolve_prs.return_value = {302: bad_pr}
            failed_github.summaries_for_run.return_value = [table]
            failed_lava = Mock()
            failed_lava.fetch_job.return_value = JobData(job_id=6001, error="fixture LAVA API failure")
            bad_args = parser().parse_args([
                "--mode", "ingest", "--export-json", "--backend", "sqlite",
                "--workflow-id", "302", "--output-dir", str(root / "output"),
            ])
            failed_output = RunOutput(root / "output")
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=failed_github), \
                    patch("qli_data_fetcher.pipeline.LavaClient", return_value=failed_lava):
                self.assertEqual(execute(bad_args, settings, failed_output), 1)
            failed_output.close()
            self.assertFalse(store.has_run(302))
            bad_json = next((root / "output").glob("*/workflow_302.json"))
            bad_payload = json.loads(bad_json.read_text(encoding="utf-8"))
            self.assertIn("N8_block_write_for_missing_LAVA_job_data",
                          [node["node"] for node in bad_payload["nodes"]])
            self.assertTrue(any(event["status"] == "failed"
                                for event in failed_output.manifest["runs"]))


if __name__ == "__main__":
    unittest.main()
