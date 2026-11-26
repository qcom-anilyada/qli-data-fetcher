import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from qli_data_fetcher.cli import parser
from qli_data_fetcher.github import IncompleteRunError
from qli_data_fetcher.models import Cell
from qli_data_fetcher.pipeline import execute
from qli_data_fetcher.runlog import RunOutput
from tests.helpers import settings_for


class PartialSummaryJsonTests(unittest.TestCase):
    def test_json_mode_exports_recovered_distro_and_reports_missing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output_root = root / "output"
            output_root.mkdir()
            settings = replace(settings_for(root / "staging.sqlite3"), github_auth_mode="gh")
            run = {
                "id": 301,
                "path": "qualcomm-linux/meta-qcom/.github/workflows/test-pr.yml@refs/heads/master",
                "_workflow_file": "test-pr.yml",
                "created_at": "2026-11-12T01:00:00Z",
                "run_started_at": "2026-11-12T01:00:00Z",
                "updated_at": "2026-11-12T01:05:00Z",
                "conclusion": "success",
            }
            pr = {
                "number": 701, "title": "feature", "user": {"login": "author"},
                "html_url": "https://github.com/qualcomm-linux/meta-qcom/pull/701",
                "state": "closed", "base": {"ref": "master"},
                "created_at": "2026-11-01T00:00:00Z", "merged_at": None,
            }
            table = {
                "distro": "qcom-distro", "source": "github_artifact", "artifact_id": 9,
                "summary_line": "Pass: 1 Fail: 0 Total: 1", "devices": ["device-A"],
                "cells": [Cell(test_name="boot", target="device-A", result="na")],
                "all_jobs": [],
            }
            github = Mock()
            github.run_by_id.return_value = run
            github.resolve_prs.return_value = {301: pr}
            github.summaries_for_run.side_effect = IncompleteRunError(
                ["nodistro: summary artifact missing"], partial_tables=[table]
            )
            args = parser().parse_args([
                "--mode", "json", "--workflow-id", "301", "--output-dir", str(output_root),
            ])
            output = RunOutput(output_root)
            try:
                with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github):
                    self.assertEqual(execute(args, settings, output), 1)
            finally:
                output.close()

            payload = json.loads((output.path / "workflow_301.json").read_text(encoding="utf-8"))
            self.assertEqual([item["distro"] for item in payload["distros"]], ["qcom-distro"])
            self.assertIn("nodistro", payload["errors"][0]["error"])
            summary_node = next(node for node in payload["nodes"]
                                if node["node"] == "N3_fetch_distro_summaries")
            self.assertEqual(summary_node["status"], "partial")
            self.assertTrue((output.path / "failed_corrupted_workflows.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
