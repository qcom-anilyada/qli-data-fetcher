import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from qli_data_fetcher.github import GitHubClient, GitHubError

from tests.helpers import settings_for


def completed(stdout=b"", stderr=b"", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class GitHubCliTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(settings_for(Path("unused.sqlite3")), github_auth_mode="gh")

    def test_gh_mode_uses_cli_auth_and_reads_json_without_extracting_token(self):
        payload = b'{"id":42553063114,"status":"completed"}'
        with patch("qli_data_fetcher.github.shutil.which", return_value="gh.exe"), \
                patch.dict("os.environ", {"GH_TOKEN": "stale-gh-token", "GITHUB_TOKEN": "stale-env-token"}), \
                patch("qli_data_fetcher.github.subprocess.run",
                      return_value=completed(stdout=payload)) as run:
            client = GitHubClient(self.settings)
            result = client.get("/repos/qualcomm-linux/meta-qcom/actions/runs/42553063114",
                                {"per_page": 100, "page": 2})

        self.assertEqual(result["id"], 42553063114)
        api_command = run.call_args.args[0]
        self.assertIn("--method", api_command)
        self.assertIn("GET", api_command)
        self.assertIn("--field", api_command)
        self.assertFalse(any("token" in str(arg).casefold() for arg in api_command))
        child_env = run.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", child_env)
        self.assertNotIn("GITHUB_TOKEN", child_env)

    def test_gh_mode_preserves_binary_artifact_response(self):
        archive = b"PK\x03\x04mock-zip"
        with patch("qli_data_fetcher.github.shutil.which", return_value="gh.exe"), \
                patch("qli_data_fetcher.github.subprocess.run",
                      return_value=completed(stdout=archive)):
            client = GitHubClient(self.settings)
            self.assertEqual(client.artifact_zip(1234), archive)

    def test_gh_mode_surfaces_cli_api_authentication_errors(self):
        with patch("qli_data_fetcher.github.shutil.which", return_value="gh.exe"), \
                patch("qli_data_fetcher.github.subprocess.run", return_value=completed(
                    stderr=b"HTTP 401: Bad credentials", returncode=1)):
            client = GitHubClient(self.settings)
            with self.assertRaisesRegex(GitHubError, "HTTP 401"):
                client.run_by_id(42553063114)

    def test_gh_mode_retries_transient_github_gateway_errors(self):
        payload = b'{"jobs":[]}'
        with patch("qli_data_fetcher.github.shutil.which", return_value="gh.exe"), \
                patch("qli_data_fetcher.github.subprocess.run", side_effect=[
                    completed(stderr=b"gh: Server Error (HTTP 502)", returncode=1),
                    completed(stdout=payload),
                ]) as run, \
                patch("qli_data_fetcher.github.time.sleep"):
            result = GitHubClient(self.settings).get("/repos/qualcomm-linux/meta-qcom/actions/runs/1/jobs")
        self.assertEqual(result, {"jobs": []})
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
