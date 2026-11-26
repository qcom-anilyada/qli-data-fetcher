import io
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from qli_data_fetcher.github import GitHubClient, GitHubError, IncompleteRunError
from tests.helpers import settings_for
from tests.test_parsing_and_resolution import SUMMARY


def summary_archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("summary.md", SUMMARY)
    return buffer.getvalue()


class GitHubArtifactFallbackTests(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as folder:
            self.settings = replace(
                settings_for(Path(folder) / "unused.sqlite3"),
                github_token="fixture-token",
                expected_master_distros=("qcom-distro",),
            )
        self.client = GitHubClient(self.settings)
        self.run = {"id": 42553063114, "_workflow_file": "test-pr.yml"}

    def test_complete_artifacts_bypass_failing_jobs_endpoint(self):
        self.client.run_artifacts = Mock(return_value=[{
            "id": 987, "name": "qcom-distro-test_job_summary",
            "expired": False, "created_at": "2026-11-20T00:00:00Z",
        }])
        self.client.run_jobs = Mock(side_effect=GitHubError("HTTP 502"))
        self.client.artifact_zip = Mock(return_value=summary_archive())

        tables = self.client.summaries_for_run(self.run, self.settings)

        self.assertEqual([table["distro"] for table in tables], ["qcom-distro"])
        self.assertEqual(len(tables[0]["cells"]), 8)
        self.client.run_jobs.assert_not_called()
        self.client.artifact_zip.assert_called_once_with(987)

    def test_partial_artifact_data_is_attached_to_incomplete_error(self):
        self.client.run_artifacts = Mock(return_value=[{
            "id": 987, "name": "qcom-distro-test_job_summary",
            "expired": False, "created_at": "2026-11-20T00:00:00Z",
        }])
        self.client.run_jobs = Mock(side_effect=GitHubError("HTTP 502"))
        self.client.artifact_zip = Mock(return_value=summary_archive())
        settings = replace(self.settings, expected_master_distros=("qcom-distro", "nodistro"))

        with self.assertRaises(IncompleteRunError) as raised:
            self.client.summaries_for_run(self.run, settings)

        self.assertEqual([table["distro"] for table in raised.exception.partial_tables], ["qcom-distro"])
        self.assertTrue(any("nodistro" in reason for reason in raised.exception.reasons))
        self.assertTrue(any("jobs listing failed" in reason for reason in raised.exception.reasons))

    def test_job_listing_requests_only_latest_attempt(self):
        self.client._pages = Mock(return_value=[])

        self.client.run_jobs(42553063114)

        self.client._pages.assert_called_once_with(
            "/repos/qualcomm-linux/meta-qcom/actions/runs/42553063114/jobs",
            "jobs", {"filter": "latest"},
        )

    def test_pr_mapping_uses_repo_comments_before_walking_each_pr(self):
        pr = {"number": 3485, "title": "feature", "updated_at": "2026-11-09T12:00:00Z"}
        self.client.repo_comments_since = Mock(return_value=[{
            "user": {"login": "github-actions[bot]"},
            "body": "Workflow run https://github.com/qualcomm-linux/meta-qcom/actions/runs/42553063114",
            "issue_url": "https://api.github.com/repos/qualcomm-linux/meta-qcom/issues/3485",
        }])
        self.client.pull_request = Mock(return_value=pr)
        self.client.pull_requests_updated = Mock(side_effect=AssertionError("slow fallback called"))
        self.client.issue_comments = Mock(side_effect=AssertionError("per-PR lookup called"))

        result = self.client.resolve_prs(
            [{"id": 42553063114, "_workflow_file": "test-pr.yml"}],
            "2026-11-09", "2026-11-09",
        )

        self.assertEqual(result, {42553063114: pr})
        self.client.pull_request.assert_called_once_with(3485)
        self.client.pull_requests_updated.assert_not_called()
        self.client.issue_comments.assert_not_called()

    def test_pr_list_stops_paging_once_dates_are_older_than_range(self):
        self.client.get = Mock(return_value=[
            {"number": 20, "updated_at": "2026-11-09T12:00:00Z"},
            {"number": 10, "updated_at": "2026-10-30T12:00:00Z"},
        ])

        result = self.client.pull_requests_updated("2026-11-01", "2026-11-10")

        self.assertEqual([item["number"] for item in result], [20])
        self.client.get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
