import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from qli_data_fetcher.github import GitHubClient, GitHubError
from tests.helpers import settings_for

RUN_URL = "https://github.com/qualcomm-linux/meta-qcom/actions/runs/{}"


def bot_comment(issue_number: int, *run_ids: int) -> dict:
    body = "\n".join(RUN_URL.format(run_id) for run_id in run_ids)
    return {
        "user": {"login": "github-actions[bot]"},
        "issue_url": f"https://api.github.com/repos/qualcomm-linux/meta-qcom/issues/{issue_number}",
        "body": f"Test results: {body}",
    }


def pull_request(number: int, title: str = "fix something") -> dict:
    return {"number": number, "title": title}


def run(run_id: int, workflow_file: str = "test-pr.yml") -> dict:
    return {"id": run_id, "_workflow_file": workflow_file}


class ResolvePrsTests(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as folder:
            base = settings_for(Path(folder) / "unused.sqlite3")
        self.settings = replace(base, github_token="fixture-token", github_workers=8)
        self.fetched = []

    def client(self, workers: int = 8) -> GitHubClient:
        client = GitHubClient(replace(self.settings, github_workers=workers))
        client.pull_requests_updated = lambda *a, **k: []
        return client

    def test_the_bot_comment_path_maps_every_run(self):
        client = self.client()
        client.repo_comments_since = lambda since: [
            bot_comment(11, 101), bot_comment(12, 102), bot_comment(13, 103),
        ]
        client.pull_request = lambda number: pull_request(number * 10)

        resolved = client.resolve_prs([run(101), run(102), run(103)],
                                      "2026-11-01", "2026-11-02")

        self.assertEqual({run_id: pr["number"] for run_id, pr in resolved.items()},
                         {101: 110, 102: 120, 103: 130})

    def test_out_of_order_completion_matches_the_serial_result(self):
        comments = [bot_comment(11, 101), bot_comment(12, 102), bot_comment(13, 103)]

        def slow_first(number):
            # Invert completion order: #11 finishes last.
            time.sleep(0.05 if number == 11 else 0.0)
            return pull_request(number * 10)

        parallel = self.client(workers=8)
        parallel.repo_comments_since = lambda since: comments
        parallel.pull_request = slow_first

        serial = self.client(workers=1)
        serial.repo_comments_since = lambda since: comments
        serial.pull_request = slow_first

        runs = [run(101), run(102), run(103)]
        self.assertEqual(parallel.resolve_prs(runs, "2026-11-01", "2026-11-02"),
                         serial.resolve_prs(runs, "2026-11-01", "2026-11-02"))

    def test_two_issues_claiming_one_run_resolve_in_discovery_order(self):
        client = self.client()
        client.repo_comments_since = lambda since: [bot_comment(11, 101), bot_comment(12, 101)]

        def slow_first(number):
            time.sleep(0.05 if number == 11 else 0.0)
            return pull_request(number * 10)

        client.pull_request = slow_first

        resolved = client.resolve_prs([run(101)], "2026-11-01", "2026-11-02")

        # The first comment wins even though its fetch completes last.
        self.assertEqual(resolved[101]["number"], 110)

    def test_one_failing_number_drops_only_itself(self):
        client = self.client()
        client.repo_comments_since = lambda since: [bot_comment(11, 101), bot_comment(12, 102)]

        def fetch(number):
            if number == 11:
                raise GitHubError("HTTP 502")
            return pull_request(number * 10)

        client.pull_request = fetch

        resolved = client.resolve_prs([run(101), run(102)], "2026-11-01", "2026-11-02")

        self.assertEqual(sorted(resolved), [102])

    def test_the_pr_scan_fallback_runs_in_parallel_and_keeps_filtering(self):
        client = self.client()
        client.repo_comments_since = lambda since: []
        prs = [pull_request(110, "[Wrynose] backport"), pull_request(120, "fix something")]
        client.pull_requests_updated = lambda *a, **k: prs
        client.issue_comments = lambda issue_number: [
            bot_comment(issue_number, 101 if issue_number == 110 else 102)]

        resolved = client.resolve_prs(
            [run(101, "test-pr.yml"), run(102, "test-pr.yml")], "2026-11-01", "2026-11-02")

        # A [Wrynose] PR title cannot own a master workflow run.
        self.assertEqual({run_id: pr["number"] for run_id, pr in resolved.items()}, {102: 120})

    def test_a_failing_comment_fetch_drops_only_that_pr(self):
        client = self.client()
        client.repo_comments_since = lambda since: []
        client.pull_requests_updated = lambda *a, **k: [pull_request(110), pull_request(120)]

        def fetch(issue_number):
            if issue_number == 110:
                raise GitHubError("HTTP 502")
            return [bot_comment(issue_number, 102)]

        client.issue_comments = fetch

        resolved = client.resolve_prs([run(101), run(102)], "2026-11-01", "2026-11-02")

        self.assertEqual(sorted(resolved), [102])


class ThreadLocalSessionTests(unittest.TestCase):
    def test_each_thread_gets_its_own_session(self):
        import threading

        with tempfile.TemporaryDirectory() as folder:
            base = settings_for(Path(folder) / "unused.sqlite3")
        client = GitHubClient(replace(base, github_token="fixture-token"))

        # A barrier guarantees both sessions exist at once, so the objects
        # cannot be a single session handed out twice.
        barrier = threading.Barrier(2)
        collected = []

        def grab():
            session = client.session
            barrier.wait(timeout=10)
            collected.append(session)

        threads = [threading.Thread(target=grab) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        main = client.session
        self.assertEqual(len(collected), 2)
        self.assertIsNot(collected[0], collected[1])
        self.assertNotIn(main, collected)
        self.assertIs(main, client.session)
        self.assertEqual(client._http().headers["Authorization"], "Bearer fixture-token")

    def test_gh_mode_has_no_http_session(self):
        with tempfile.TemporaryDirectory() as folder:
            base = settings_for(Path(folder) / "unused.sqlite3")
        import shutil
        from unittest.mock import patch

        with patch.object(shutil, "which", return_value="C:/gh.exe"):
            client = GitHubClient(replace(base, github_auth_mode="gh"))

        self.assertIsNone(client.session)
        with self.assertRaises(GitHubError):
            client._http()


if __name__ == "__main__":
    unittest.main()
