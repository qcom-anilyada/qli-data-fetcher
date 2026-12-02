"""--start-date/--end-date name Asia/Kolkata days, not UTC days.

GitHub reads a bare YYYY-MM-DD in its `created` qualifier as a UTC day. Passing
our dates through unconverted shifted every window 5h30m at both edges: for the
real range 2026-11-29..2026-11-30 it pulled in 30 runs belonging to IST
2026-12-01 and dropped 24 that belonged to IST 2026-11-29. The timestamps in
these tests are taken from that measurement.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from qli_data_fetcher.config import IST, ist_bounds, ist_day, parse_instant
from qli_data_fetcher.github import GitHubClient
from qli_data_fetcher.pipeline import _run_day

from tests.helpers import settings_for


# The two runs that bracket the reported bug. Both are UTC, as GitHub reports.
FIRST_OF_IST_DAY = "2026-11-28T19:09:35Z"      # = 2026-11-29T00:39:35+05:30
PAST_THE_IST_DAY = "2026-11-30T22:29:15Z"      # = 2026-12-01T03:59:15+05:30


class ParseInstantTests(unittest.TestCase):
    def test_both_upstream_forms_parse_to_the_same_instant(self):
        self.assertEqual(parse_instant("2026-11-30T22:29:15Z"),
                         parse_instant("2026-12-01T03:59:15+05:30"))

    def test_a_value_without_an_offset_is_read_as_utc(self):
        parsed = parse_instant("2026-11-30T22:29:15")
        if parsed is None:
            self.fail("an offset-less timestamp must still parse")
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_unusable_values_return_none_rather_than_raising(self):
        for value in (None, "", "   ", "not a timestamp", "2026-13-45T99:99:99Z"):
            with self.subTest(value=value):
                self.assertIsNone(parse_instant(value))


class IstBoundsTests(unittest.TestCase):
    def test_the_window_is_a_full_inclusive_ist_day_range(self):
        low, high = ist_bounds("2026-11-29", "2026-11-30")
        self.assertEqual(low.isoformat(), "2026-11-29T00:00:00+05:30")
        self.assertEqual(high.isoformat(), "2026-11-30T23:59:59+05:30")

    def test_a_single_day_range_is_that_one_day(self):
        low, high = ist_bounds("2026-11-29", "2026-11-29")
        self.assertEqual(low.isoformat(), "2026-11-29T00:00:00+05:30")
        self.assertEqual(high.isoformat(), "2026-11-29T23:59:59+05:30")

    def test_the_boundary_runs_fall_on_the_sides_the_user_expects(self):
        low, high = ist_bounds("2026-11-29", "2026-11-30")
        first = parse_instant(FIRST_OF_IST_DAY)
        past = parse_instant(PAST_THE_IST_DAY)
        if first is None or past is None:
            self.fail("fixture timestamps must parse")
        # 00:39 IST on the first day: previously dropped.
        self.assertTrue(low <= first <= high)
        # 03:59 IST the morning after the last day: previously pulled in.
        self.assertFalse(low <= past <= high)

    def test_midnight_and_the_last_second_of_the_range_are_both_inside(self):
        low, high = ist_bounds("2026-11-29", "2026-11-30")
        first = datetime(2026, 11, 29, 0, 0, 0, tzinfo=IST)
        last = datetime(2026, 11, 30, 23, 59, 59, tzinfo=IST)
        self.assertTrue(low <= first <= high)
        self.assertTrue(low <= last <= high)


class IstDayTests(unittest.TestCase):
    def test_an_early_morning_ist_run_belongs_to_the_ist_day(self):
        self.assertEqual(ist_day(PAST_THE_IST_DAY), "2026-12-01")
        self.assertEqual(ist_day(FIRST_OF_IST_DAY), "2026-11-29")

    def test_an_unparseable_timestamp_yields_an_empty_day(self):
        self.assertEqual(ist_day(None), "")
        self.assertEqual(ist_day("whenever"), "")

    def test_run_day_reports_the_ist_day_of_a_run(self):
        # This is what a --workflow-id run stores as sync_progress.date_from.
        self.assertEqual(_run_day({"created_at": PAST_THE_IST_DAY}), "2026-12-01")
        self.assertEqual(_run_day({}), "")


def client() -> GitHubClient:
    with tempfile.TemporaryDirectory() as folder:
        settings = replace(settings_for(Path(folder) / "unused.sqlite3"),
                           github_token="fixture-token")
    return GitHubClient(settings)


class WorkflowRunsQueryTests(unittest.TestCase):
    def setUp(self):
        self.client = client()

    def test_the_created_filter_carries_the_ist_offset(self):
        self.client._pages = Mock(return_value=[])

        self.client.workflow_runs("2026-11-29", "2026-11-30")

        expected = "2026-11-29T00:00:00+05:30..2026-11-30T23:59:59+05:30"
        self.assertEqual([call.args[2]["created"] for call in self.client._pages.call_args_list],
                         [expected, expected])

    def test_both_workflow_files_are_queried_with_the_same_window(self):
        self.client._pages = Mock(return_value=[])

        self.client.workflow_runs("2026-11-29", "2026-11-30")

        paths = [call.args[0] for call in self.client._pages.call_args_list]
        self.assertEqual(paths, [
            "/repos/qualcomm-linux/meta-qcom/actions/workflows/test-pr.yml/runs",
            "/repos/qualcomm-linux/meta-qcom/actions/workflows/test-pr-wrynose.yml/runs",
        ])


class ResolvePrsSinceTests(unittest.TestCase):
    def setUp(self):
        self.client = client()

    def test_the_comment_scan_starts_at_the_ist_midnight_in_utc(self):
        self.client.repo_comments_since = Mock(return_value=[])
        self.client.pull_requests_updated = Mock(return_value=[])
        self.client.issue_comments = Mock(return_value=[])

        self.client.resolve_prs([{"id": 1, "_workflow_file": "test-pr.yml"}],
                                "2026-11-29", "2026-11-30")

        # 2026-11-29T00:00+05:30 is 2026-11-28T18:30Z. Using the date verbatim
        # started the scan at 2026-11-29T00:00Z -- 5h30m into the window, past
        # the bot comments for every run triggered in the early IST hours.
        self.client.repo_comments_since.assert_called_once_with("2026-11-28T18:30:00Z")


class PullRequestsUpdatedTests(unittest.TestCase):
    def setUp(self):
        self.client = client()

    def test_a_pr_updated_before_utc_midnight_is_still_inside_the_ist_window(self):
        # 2026-11-28T20:00Z is 2026-11-29T01:30 IST: inside the range, but its
        # UTC date prefix reads 2026-11-28, so the old comparison dropped it and
        # then stopped paging on it.
        self.client.get = Mock(return_value=[
            {"number": 31, "updated_at": "2026-11-30T09:00:00Z"},
            {"number": 30, "updated_at": "2026-11-28T20:00:00Z"},
        ])

        result = self.client.pull_requests_updated("2026-11-29", "2026-11-30")

        self.assertEqual([item["number"] for item in result], [31, 30])
        self.client.get.assert_called_once()

    def test_a_pr_updated_after_the_last_ist_second_is_excluded(self):
        self.client.get = Mock(return_value=[
            {"number": 41, "updated_at": "2026-11-30T22:29:15Z"},   # IST 12-01
            {"number": 40, "updated_at": "2026-11-30T09:00:00Z"},
        ])

        result = self.client.pull_requests_updated("2026-11-29", "2026-11-30")

        self.assertEqual([item["number"] for item in result], [40])

    def test_paging_still_stops_at_a_genuinely_older_pr(self):
        self.client.get = Mock(return_value=[
            {"number": 20, "updated_at": "2026-11-30T09:00:00Z"},
            {"number": 10, "updated_at": "2026-10-30T12:00:00Z"},
        ])

        result = self.client.pull_requests_updated("2026-11-29", "2026-11-30")

        self.assertEqual([item["number"] for item in result], [20])
        self.client.get.assert_called_once()

    def test_a_pr_with_no_usable_timestamp_is_skipped_not_treated_as_ancient(self):
        self.client.get = Mock(return_value=[
            {"number": 51, "updated_at": None},
            {"number": 50, "updated_at": "2026-11-30T09:00:00Z"},
        ])

        result = self.client.pull_requests_updated("2026-11-29", "2026-11-30")

        self.assertEqual([item["number"] for item in result], [50])


class StorageTimestampTests(unittest.TestCase):
    """_ist now shares the one parser; its output must not have moved."""

    def test_the_canonical_varchar_form_is_unchanged(self):
        from qli_data_fetcher.storage import _ist

        self.assertEqual(_ist("2026-11-30T22:29:15Z"), "2026-12-01T03:59:15+05:30")
        self.assertEqual(_ist("2026-12-01T03:59:15+05:30"), "2026-12-01T03:59:15+05:30")
        self.assertEqual(_ist("2026-11-30 22:29:15"), "2026-12-01T03:59:15+05:30")
        self.assertIsNone(_ist(None))
        self.assertIsNone(_ist(""))
        # Unconvertible input is handed through rather than dropped.
        self.assertEqual(_ist("whenever"), "whenever")

    def test_utc_and_ist_spellings_of_one_instant_agree(self):
        from qli_data_fetcher.storage import _ist

        instant = datetime(2026, 11, 30, 22, 29, 15, tzinfo=timezone.utc)
        self.assertEqual(_ist(instant.isoformat()),
                         _ist(instant.astimezone(IST).isoformat()))


if __name__ == "__main__":
    unittest.main()
