"""Unfinished GitHub runs must not be ingested.

Ingestion is insert-only and guarded by run id, so a run stored while GitHub is
still working on it would keep its half-filled matrix forever: the next pass
over the same window sees the run id and skips it. Selection therefore drops
anything without a conclusion, in every mode.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from qli_data_fetcher import report
from qli_data_fetcher.cli import parser
from qli_data_fetcher.models import Cell, JobData, SuiteData
from qli_data_fetcher.pipeline import _is_finished, execute
from qli_data_fetcher.runlog import RunOutput
from qli_data_fetcher.storage import Store

from tests.helpers import settings_for


def run_object(run_id: int, status: str | None, conclusion: str | None) -> dict:
    run = {"id": run_id,
           "path": "qualcomm-linux/meta-qcom/.github/workflows/test-pr.yml@refs/heads/master",
           "_workflow_file": "test-pr.yml", "created_at": "2026-11-12T01:00:00Z",
           "run_started_at": "2026-11-12T01:00:00Z", "updated_at": "2026-11-12T01:05:00Z",
           "conclusion": conclusion}
    if status is not None:
        run["status"] = status
    return run


class IsFinishedTests(unittest.TestCase):
    def test_a_completed_run_with_a_conclusion_is_finished(self):
        self.assertTrue(_is_finished(run_object(1, "completed", "success")))

    def test_cancelled_and_failed_runs_are_finished_and_still_worth_storing(self):
        for conclusion in ("failure", "cancelled", "timed_out", "action_required"):
            with self.subTest(conclusion=conclusion):
                self.assertTrue(_is_finished(run_object(1, "completed", conclusion)))

    def test_anything_without_a_conclusion_is_unfinished(self):
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with self.subTest(status=status):
                self.assertFalse(_is_finished(run_object(1, status, None)))

    def test_an_empty_conclusion_counts_as_no_conclusion(self):
        self.assertFalse(_is_finished(run_object(1, "completed", "")))

    def test_an_absent_status_is_accepted_when_there_is_a_conclusion(self):
        # A stored snapshot, or an older fixture, may carry no status field.
        self.assertTrue(_is_finished(run_object(1, None, "success")))

    def test_a_conclusion_without_a_terminal_status_is_still_refused(self):
        # GitHub does not produce this pair; refusing it keeps the rule one-way.
        self.assertFalse(_is_finished(run_object(1, "in_progress", "success")))


def github_double(runs: list, pr_run_ids: set) -> Mock:
    """A GitHub client that serves `runs` and maps only `pr_run_ids` to a PR."""
    github = Mock()
    github.workflow_runs.return_value = list(runs)
    by_id = {int(run["id"]): run for run in runs}
    github.run_by_id.side_effect = lambda run_id: by_id[int(run_id)]

    def resolve(selected, start_date, end_date):
        return {int(run["id"]): {"number": 700 + int(run["id"]), "title": "feature",
                                 "user": {"login": "author"},
                                 "html_url": "https://github.com/x/y/pull/%d" % int(run["id"]),
                                 "state": "closed", "base": {"ref": "master"},
                                 "created_at": "2026-11-01T00:00:00Z", "merged_at": None}
                for run in selected if int(run["id"]) in pr_run_ids}

    def summaries(raw_run, settings):
        # Fresh cells per run: the pipeline resolves identifiers in place.
        job_id = 6000 + int(raw_run["id"])
        cell = Cell(test_name="boot", target="device-A", result="pass",
                    lava_job_id=job_id, lava_suite_id=job_id + 1, lava_test_id=job_id + 2,
                    lava_url="https://lava.infra.foundries.io/results/testcase/%d" % (job_id + 2))
        return [{"distro": "qcom-distro", "source": "fixture", "artifact_id": 1,
                 "summary_line": "Pass: 1 Fail: 0 Total: 1", "devices": ["device-A"],
                 "cells": [cell], "all_jobs": []}]

    github.resolve_prs.side_effect = resolve
    github.summaries_for_run.side_effect = summaries
    return github


def lava_double() -> Mock:
    lava = Mock()

    def fetch_job(job_id, *rest, **kwargs):
        return JobData(
            job_id=int(job_id), device="device-A", device_type="type-A", worker="worker-A",
            status="complete", duration_seconds=60, created_at="2026-11-12T01:00:00Z",
            started_at="2026-11-12T01:01:00Z",
            suites=[SuiteData(suite_id=int(job_id) + 1, raw_name="1_boot", name="boot",
                              cases=[{"name": "boot", "result": "pass"}])],
            testcase_index=[{"name": "boot", "lava_test_id": int(job_id) + 2,
                             "lava_suite_id": int(job_id) + 1, "suite_name": "boot"}],
        )

    lava.fetch_job.side_effect = fetch_job
    lava.fetch_log.return_value = "boot log text"
    return lava


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "staging.sqlite3"
        self.settings = replace(settings_for(self.db_path), github_token="test-token",
                                lava_username="lava-user", lava_token="lava-token")

    def tearDown(self):
        self.temp.cleanup()

    def ingest(self, runs: list, pr_run_ids: set, *extra: str) -> tuple:
        args = parser().parse_args([
            "--mode", "ingest", "--backend", "sqlite", "--sync-tracking", "off",
            "--output-dir", str(self.root / "output"),
        ] + list(extra))
        github = github_double(runs, pr_run_ids)
        lava = lava_double()
        output = RunOutput(self.root / "output")
        try:
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github), \
                    patch("qli_data_fetcher.pipeline.LavaClient", return_value=lava):
                code = execute(args, self.settings, output)
            return code, dict(output.manifest), output.path
        finally:
            output.close()

    def stored_run_ids(self) -> set:
        conn = sqlite3.connect(self.db_path)
        try:
            return {int(row[0]) for row in conn.execute("SELECT run_id FROM workflow_run")}
        finally:
            conn.close()

    def node(self, manifest: dict, name: str) -> dict:
        return next(node for node in manifest["nodes"] if node["node"] == name)

    def test_a_range_ingests_the_finished_runs_and_leaves_the_running_ones(self):
        runs = [run_object(501, "completed", "success"),
                run_object(502, "in_progress", None),
                run_object(503, "queued", None),
                run_object(504, "completed", "cancelled")]
        code, manifest, _ = self.ingest(runs, {501, 502, 503, 504},
                                        "--start-date", "2026-11-12", "--end-date", "2026-11-12")

        self.assertEqual(code, 0)
        # A cancelled run is finished, so it is stored like any other.
        self.assertEqual(self.stored_run_ids(), {501, 504})
        counts = self.node(manifest, "N1_select_workflows")["counts"]
        self.assertEqual(counts, {"selected_runs": 2, "already_ingested": 0, "in_progress": 2})
        self.assertEqual(manifest["selected"], 2)
        self.assertEqual(manifest["skipped_in_progress"], 2)

        skipped = {event["run_id"]: event for event in manifest["runs"]
                   if event["status"] == "skipped_in_progress"}
        self.assertEqual(set(skipped), {502, 503})
        self.assertEqual(skipped[502]["run_status"], "in_progress")
        self.assertIsNone(skipped[502]["conclusion"])
        self.assertEqual(skipped[502]["workflow_file"], "test-pr.yml")
        # No PR lookup, no artifact download and no LAVA work for a skipped run.
        self.assertEqual({node.get("run_id") for node in manifest["nodes"]} & {502, 503}, set())

    def test_a_skipped_run_is_picked_up_by_the_next_pass_once_it_finishes(self):
        first_code, first_manifest, _ = self.ingest(
            [run_object(505, "in_progress", None)], {505},
            "--start-date", "2026-11-12", "--end-date", "2026-11-12")
        self.assertEqual(first_code, 0)
        self.assertEqual(self.stored_run_ids(), set())
        self.assertEqual(first_manifest["selected"], 0)
        self.assertEqual(first_manifest["skipped_in_progress"], 1)

        second_code, second_manifest, _ = self.ingest(
            [run_object(505, "completed", "success")], {505},
            "--start-date", "2026-11-12", "--end-date", "2026-11-12")
        self.assertEqual(second_code, 0)
        self.assertEqual(self.stored_run_ids(), {505})
        self.assertEqual(second_manifest["skipped_in_progress"], 0)

    def test_workflow_id_pointing_at_an_unfinished_run_writes_nothing(self):
        code, manifest, _ = self.ingest([run_object(506, "in_progress", None)], {506},
                                        "--workflow-id", "506")
        self.assertEqual(code, 0)
        self.assertEqual(self.stored_run_ids(), set())
        self.assertEqual(manifest["selected"], 0)
        self.assertEqual(manifest["skipped_in_progress"], 1)
        self.assertEqual([event["status"] for event in manifest["runs"]],
                         ["skipped_in_progress"])

    def test_json_mode_previews_the_same_selection_as_an_ingest(self):
        args = parser().parse_args([
            "--mode", "json", "--workflow-id", "507",
            "--output-dir", str(self.root / "output"),
        ])
        github = github_double([run_object(507, "queued", None)], {507})
        output = RunOutput(self.root / "output")
        try:
            with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github), \
                    patch("qli_data_fetcher.pipeline.LavaClient", return_value=lava_double()):
                self.assertEqual(execute(args, self.settings, output), 0)
            manifest = dict(output.manifest)
        finally:
            output.close()
        self.assertEqual(manifest["selected"], 0)
        self.assertEqual(manifest["skipped_in_progress"], 1)
        github.resolve_prs.assert_not_called()
        self.assertEqual(list((self.root / "output").glob("*/workflow_507.json")), [])

    def test_the_report_names_the_skip_rather_than_losing_it(self):
        _, manifest, run_dir = self.ingest(
            [run_object(508, "completed", "success"), run_object(509, "in_progress", None)],
            {508, 509}, "--start-date", "2026-11-12", "--end-date", "2026-11-12")
        model = report.build_report_model(run_dir, manifest=manifest)

        rows = [row for row in model["skipped"] if row["kind"] == "still running"]
        self.assertEqual([row["run_id"] for row in rows], [509])
        self.assertIn("not finished", rows[0]["reason"])

        row_509 = next(row for row in model["workflows"] if row["run_id"] == 509)
        self.assertEqual(row_509["status"], "skipped_in_progress")
        # The run did reach a terminal state, so the report must not call the
        # whole run partial on its account.
        self.assertEqual(model["outcome"]["status"], "ok")

        selection = next(step for step in model["steps"]
                         if step["node"] == "N1_select_workflows")
        self.assertIn("still running on GitHub, skipped",
                      [metric["label"] for metric in selection["metrics"]])
        self.assertTrue(any("still running" in decision["text"]
                            for decision in selection["decisions"]))


class StoredRunGuardTests(unittest.TestCase):
    """The existing guard still runs after the new filter."""

    def test_an_already_ingested_finished_run_is_still_reported_as_such(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings = replace(settings_for(root / "staging.sqlite3"),
                               github_token="test-token", lava_username="u", lava_token="t")
            store = Store("sqlite", settings)
            store.ensure_schema()

            runs = [run_object(510, "completed", "success")]
            github = github_double(runs, {510})
            args = parser().parse_args([
                "--mode", "ingest", "--backend", "sqlite", "--sync-tracking", "off",
                "--start-date", "2026-11-12", "--end-date", "2026-11-12",
                "--output-dir", str(root / "output"),
            ])
            for expected_events in (["ingested"], ["already_ingested"]):
                output = RunOutput(root / "output")
                try:
                    with patch("qli_data_fetcher.pipeline.GitHubClient", return_value=github), \
                            patch("qli_data_fetcher.pipeline.LavaClient",
                                  return_value=lava_double()):
                        self.assertEqual(execute(args, settings, output), 0)
                    statuses = [event["status"] for event in output.manifest["runs"]]
                finally:
                    output.close()
                self.assertEqual(statuses, expected_events)


if __name__ == "__main__":
    unittest.main()
