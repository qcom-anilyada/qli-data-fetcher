from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from qli_data_fetcher import report
from qli_data_fetcher.pipeline import _duration_summary


def node(name, run_id=None, status="ok", counts=None, seconds=1.0, started=None, error=None):
    entry = {
        "node": name,
        "run_id": run_id,
        "status": status,
        "started_at_ist": started or "2026-11-26T10:00:00+05:30",
        "finished_at_ist": started or "2026-11-26T10:00:01+05:30",
        "duration_seconds": seconds,
    }
    if counts is not None:
        entry["counts"] = counts
    if error is not None:
        entry["error"] = error
    return entry


def write_run(path, manifest, issues=None, files=None):
    path.mkdir(parents=True, exist_ok=True)
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if issues:
        with (path / "failed_corrupted_workflows.jsonl").open("w", encoding="utf-8") as handle:
            for row in issues:
                handle.write(json.dumps(row) + "\n")
    for name, payload in (files or {}).items():
        (path / name).write_text(json.dumps(payload), encoding="utf-8")
    return path


class ReportModelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def build(self, manifest, issues=None, files=None, name="run"):
        run_dir = write_run(self.root / name, manifest, issues, files)
        return report.build_report_model(run_dir)

    def test_terminal_events_collapse_into_one_row_per_workflow(self):
        model = self.build({
            "mode": "ingest", "backend": "sqlite", "selected": 1,
            "nodes": [node("N9_write_workflow_transaction", 500, counts={"backend": "sqlite"})],
            "runs": [
                {"status": "json_exported", "run_id": 500, "at_ist": "2026-11-26T10:00:00+05:30",
                 "file": "workflow_500.json"},
                {"status": "ingested", "run_id": 500, "at_ist": "2026-11-26T10:00:01+05:30"},
            ],
        })
        self.assertEqual(len(model["workflows"]), 1)
        row = model["workflows"][0]
        self.assertEqual(row["status"], "ingested")
        self.assertTrue(row["exported_json"])
        self.assertEqual(len(row["events"]), 2)

    def test_workflow_with_no_terminal_event_is_incomplete(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N3_fetch_distro_summaries", 77, counts={"distros": 1}),
                      node("N9_write_workflow_transaction", 88, counts={"backend": "sqlite"})],
            "runs": [{"status": "ingested", "run_id": 88, "at_ist": "2026-11-26T10:00:01+05:30"}],
        })
        statuses = {row["run_id"]: row["status"] for row in model["workflows"]}
        self.assertEqual(statuses[77], "incomplete")
        self.assertEqual(statuses[88], "ingested")

    def test_run_wide_and_sentinel_run_ids_make_no_workflow_rows(self):
        model = self.build({
            "mode": "logs-only",
            "nodes": [node("N1_read_JSON_manifest", None, counts={"files": 1}),
                      node("N3_fetch_and_store_Qt_logs", 0, counts={"jobs": 4, "errors": 0})],
            "runs": [{"status": "logs_fetched", "run_id": 0, "at_ist": "2026-11-26T10:00:00+05:30"},
                     {"status": "started", "run_id": None, "at_ist": "2026-11-26T10:00:00+05:30"}],
        })
        self.assertEqual(model["workflows"], [])
        self.assertTrue(model["global_events"])

    def test_progress_marks_steps_the_run_never_reached(self):
        model = self.build({
            "mode": "json",
            "nodes": [node("N1_select_workflows", None, counts={"selected_runs": 2}),
                      node("N2_resolve_PR_associations", None, counts={"mapped": 2, "unmapped": 0})],
            "runs": [],
        })
        progress = {row["node"]: row["status"] for row in model["progress"]}
        self.assertEqual(progress["N1_select_workflows"], "ok")
        self.assertEqual(progress["N7_export_JSON_if_requested"], "not reached")

    def test_progress_marks_alternate_branches_as_not_taken(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N9_write_workflow_transaction", 1, counts={"backend": "sqlite"})],
            "runs": [{"status": "ingested", "run_id": 1, "at_ist": "2026-11-26T10:00:01+05:30"}],
        })
        progress = {row["node"]: row["status"] for row in model["progress"]}
        self.assertEqual(progress["N8_block_write_for_incomplete_workflow"], "not taken")

    def test_steps_that_ran_outside_the_expected_sequence_still_appear(self):
        model = self.build({
            "mode": "json",
            "nodes": [node("N99_future_step", None, counts={"widgets": 3})],
            "runs": [],
        })
        unexpected = [row for row in model["progress"] if row.get("unexpected")]
        self.assertEqual([row["node"] for row in unexpected], ["N99_future_step"])

    def test_known_counts_are_labelled_and_unknown_ones_fall_back(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N5_parallel_LAVA_XMLRPC_enrichment", 1,
                           counts={"requested_jobs": 3, "brand_new_counter": 7})],
            "runs": [],
        })
        labels = {m["key"]: m["label"] for m in model["steps"][0]["metrics"]}
        self.assertNotEqual(labels["requested_jobs"], "requested_jobs")
        self.assertEqual(labels["brand_new_counter"], "brand new counter")

    def test_unknown_node_still_renders_with_an_empty_purpose(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N42_something_new", 1, counts={"things": 1})],
            "runs": [],
        })
        self.assertEqual(model["steps"][0]["purpose"], "")
        self.assertEqual(model["steps"][0]["metrics"][0]["value"], 1)

    def test_percentiles_agree_with_the_pipeline_summary(self):
        values = [1.0, 3.0, 5.0, 9.0]
        mine = report._percentiles(values)
        theirs = _duration_summary({1: 1.0, 2: 3.0, 3: 5.0, 4: 9.0})
        self.assertEqual(mine["median_seconds"], theirs["median_seconds"])
        self.assertEqual(mine["p95_seconds"], theirs["p95_seconds"])
        self.assertEqual(mine["max_seconds"], theirs["max_seconds"])
        self.assertEqual(mine["count"], theirs["timing_jobs"])

    def test_booleans_are_reported_as_flags_and_never_summed(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N2_map_PR_to_workflow", i, counts={"mapped": True}) for i in (1, 2, 3)],
            "runs": [],
        })
        kinds = {m["kind"] for step in model["steps"] for m in step["metrics"]}
        self.assertEqual(kinds, {"bool"})
        for step in model["steps"]:
            self.assertEqual(step["headline"], [])

    def test_counts_may_be_a_list_a_scalar_or_absent(self):
        model = self.build({
            "mode": "cleanup",
            "nodes": [node("N2_execute_confirmed_cleanup", None, counts=[11, 22]),
                      node("N1_cleanup_dry_run", None, counts=4),
                      node("N0_cleanup_preflight", None, counts=None)],
            "runs": [],
        })
        kinds = {step["node"]: step["counts_kind"] for step in model["steps"]}
        self.assertEqual(kinds["N2_execute_confirmed_cleanup"], "list")
        self.assertEqual(kinds["N1_cleanup_dry_run"], "scalar")
        self.assertEqual(kinds["N0_cleanup_preflight"], "absent")

    def test_zero_duration_steps_do_not_divide_by_zero(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N4_build_unique_LAVA_job_worklist", 1, seconds=0.0,
                           counts={"unique_jobs": 0})],
            "runs": [],
        })
        self.assertEqual(model["steps"][0]["share_pct"], 0.0)
        self.assertEqual(model["clock"]["instrumented_seconds"], 0.0)

    def test_issue_rows_are_capped_but_the_count_stays_whole(self):
        total = report.ISSUE_ROWS_CAP + 100
        issues = [{"run_id": 900 + (i % 5), "category": "unresolved_LAVA_cell",
                   "node": "N6_resolve_matrix_cell_identifiers",
                   "reason": "could not verify candidate LAVA job(s) [%d]" % i,
                   "at_ist": "2026-11-26T10:00:00+05:30", "test_name": "boot"}
                  for i in range(total)]
        model = self.build({"mode": "ingest",
                            "nodes": [node("N6_resolve_matrix_cell_identifiers", 900)],
                            "runs": []}, issues=issues)
        group = model["issues"]["groups"][0]
        self.assertEqual(model["issues"]["total"], total)
        self.assertEqual(group["count"], total)
        self.assertEqual(group["shown"], report.ISSUE_ROWS_CAP)
        self.assertTrue(group["truncated"])
        hit = {row["name"]: row["hit"] for row in model["limits"]}
        self.assertTrue(hit["Issue rows per category"])

    def test_near_identical_issue_reasons_fold_into_one_pattern(self):
        issues = [{"run_id": 1, "category": "unresolved_LAVA_cell", "node": "N6_x",
                   "reason": "could not verify candidate LAVA job(s) [%d]" % i,
                   "at_ist": "2026-11-26T10:00:00+05:30"} for i in range(20)]
        model = self.build({"mode": "ingest", "nodes": [], "runs": []}, issues=issues)
        patterns = model["issues"]["groups"][0]["patterns"]
        self.assertEqual(len(patterns), 1)
        self.assertEqual(patterns[0]["count"], 20)

    def test_a_corrupt_issue_line_does_not_lose_the_others(self):
        run_dir = self.root / "badissues"
        run_dir.mkdir(parents=True)
        (run_dir / "manifest.json").write_text(json.dumps({"mode": "ingest", "nodes": [], "runs": []}),
                                               encoding="utf-8")
        (run_dir / "failed_corrupted_workflows.jsonl").write_text(
            '{"run_id": 1, "category": "pr_unmapped", "node": "N2", "reason": "no PR"}\n'
            "{not json at all}\n",
            encoding="utf-8")
        model = report.build_report_model(run_dir)
        self.assertEqual(model["issues"]["total"], 2)
        categories = {g["category"] for g in model["issues"]["groups"]}
        self.assertIn("pr_unmapped", categories)
        self.assertIn("_unparseable", categories)

    def test_blocked_and_skipped_steps_show_up_as_decisions(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [
                node("N8_block_write_for_incomplete_workflow", 5, status="blocked",
                     counts={"database_write": False, "reason": "incomplete_distro_data"}),
                node("N9_write_workflow_transaction", 6, status="skipped_already_ingested",
                     counts={"backend": "sqlite"}),
            ],
            "runs": [{"status": "already_ingested", "run_id": 6,
                      "at_ist": "2026-11-26T10:00:00+05:30", "workflow_file": "test-pr.yml"}],
        })
        kinds = {row["kind"] for row in model["skipped"]}
        self.assertEqual(kinds, {"write blocked", "write skipped", "already ingested"})
        blocked = model["steps"][0]
        self.assertTrue(any("refused" in d["text"] for d in blocked["decisions"]))

    def test_already_ingested_phases_are_distinguished(self):
        model = self.build({
            "mode": "ingest", "nodes": [], "runs": [
                {"status": "already_ingested", "run_id": 1, "at_ist": "2026-11-26T10:00:00+05:30",
                 "skipped_nodes": 7},
                {"status": "already_ingested", "run_id": 2, "at_ist": "2026-11-26T10:00:00+05:30",
                 "workflow_file": "test-pr.yml"},
                {"status": "already_ingested", "run_id": 3, "at_ist": "2026-11-26T10:00:00+05:30",
                 "reason": "present at write time"},
            ],
        })
        phases = {row["run_id"]: row["phase"] for row in model["skipped"]}
        self.assertEqual(len(set(phases.values())), 3)

    def test_workflow_summary_leaves_out_the_bulk(self):
        marker = "x" * 500
        payload = {
            "workflow": {"run_id": 321, "pr_number": 9, "workflow_file": "test-pr.yml",
                         "conclusion": "success", "created_at": "2026-11-23T02:56:48Z"},
            "pull_request": {"pr_number": 9, "pr_title": "a title"},
            "distros": [{"distro": "qcom-distro", "source": "artifact", "devices": ["d1"],
                         "cells": [{"test_name": "boot", "target": "d1", "result": "pass",
                                    "raw_cell": marker},
                                   {"test_name": "boot2", "target": "d1", "result": "fail",
                                    "raw_cell": marker, "unresolved_reason": "no job"}]}],
            "lava_jobs": [{"job_id": 1, "status": "complete", "duration_seconds": 12.0,
                           "suites": [{"suite_id": 1, "cases": [{"name": "boot", "log": marker}]}]}],
            "qt_logs": {"status": "ok", "raw_log_text": marker},
        }
        model = self.build({"mode": "ingest", "nodes": [], "runs": [],
                            "json_files": ["workflow_321.json"]},
                           files={"workflow_321.json": payload})
        detail = model["workflow_details"][0]
        serialised = json.dumps(detail)
        self.assertNotIn(marker, serialised)
        self.assertNotIn("raw_log_text", serialised)
        self.assertEqual(detail["cell_count"], 2)
        self.assertEqual(detail["unresolved_cells"], 1)
        self.assertEqual(detail["distros"][0]["cells"], 2)
        self.assertEqual(detail["suite_count"], 1)
        self.assertEqual(detail["job_duration"]["max_seconds"], 12.0)

    def test_a_snapshot_written_from_the_raw_github_run_is_still_summarised(self):
        payload = {
            "workflow": {"id": 45103057530, "display_title": "Tests triggered by PR",
                         "path": ".github/workflows/test-pr-wrynose.yml",
                         "_workflow_file": "test-pr-wrynose.yml", "conclusion": "success"},
            "pull_request": None,
            "error": "PR mapping unresolved",
        }
        model = self.build({"mode": "ingest", "nodes": [], "runs": [],
                            "json_files": ["workflow_45103057530.json"]},
                           files={"workflow_45103057530.json": payload})
        detail = model["workflow_details"][0]
        self.assertEqual(detail["run_id"], 45103057530)
        self.assertEqual(detail["workflow_file"], "test-pr-wrynose.yml")
        self.assertEqual(detail["export_error"], "PR mapping unresolved")

    def test_a_missing_selected_total_is_recovered_from_the_selection_step(self):
        model = self.build({
            "mode": "ingest", "interrupted": True,
            "nodes": [node("N1_select_workflows", None,
                           counts={"selected_runs": 197, "already_ingested": 0})],
            "runs": [],
        })
        self.assertEqual(model["kpis"]["selected"], 197)
        self.assertTrue(any("never started" in w for w in model["warnings"]))
        self.assertEqual(model["outcome"]["status"], "interrupted")

    def test_time_outside_any_step_is_reported_separately(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [dict(node("N1_select_workflows", None, seconds=1.0),
                           started_at_ist="2026-11-26T10:00:10+05:30",
                           finished_at_ist="2026-11-26T10:00:11+05:30")],
            "runs": [], "created_at_ist": "2026-11-26T10:00:00+05:30",
        })
        self.assertAlmostEqual(model["clock"]["wall_seconds"], 11.0, places=1)
        self.assertAlmostEqual(model["clock"]["instrumented_seconds"], 1.0, places=1)
        self.assertAlmostEqual(model["clock"]["outside_steps_seconds"], 10.0, places=1)

    def test_a_manifest_with_the_wrong_types_degrades_to_warnings(self):
        model = self.build({"mode": "ingest", "nodes": "not-a-list", "runs": {"also": "wrong"}})
        self.assertEqual(model["steps"], [])
        self.assertEqual(model["workflows"], [])
        self.assertEqual(len(model["warnings"]), 2)

    def test_a_missing_manifest_still_produces_a_model(self):
        run_dir = self.root / "empty"
        run_dir.mkdir()
        model = report.build_report_model(run_dir)
        self.assertEqual(model["steps"], [])
        self.assertTrue(any("manifest.json is missing" in w for w in model["warnings"]))

    def test_the_live_manifest_dict_is_used_without_reading_the_file(self):
        run_dir = self.root / "live"
        run_dir.mkdir()
        model = report.build_report_model(run_dir, manifest={
            "mode": "json", "nodes": [node("N1_select_workflows", None,
                                           counts={"selected_runs": 1})], "runs": []})
        self.assertEqual(len(model["steps"]), 1)
        self.assertEqual(model["warnings"], [])

    def test_steps_are_ordered_by_when_they_ran(self):
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N3_fetch_distro_summaries", 2, started="2026-11-26T10:00:05+05:30"),
                      node("N3_fetch_distro_summaries", 1, started="2026-11-26T10:00:01+05:30")],
            "runs": [],
        })
        self.assertEqual([s["run_id"] for s in model["steps"]], [1, 2])
        self.assertEqual([s["i"] for s in model["steps"]], [1, 2])

    def test_issues_attach_to_the_step_that_produced_them(self):
        issues = [{"run_id": 7, "category": "pr_unmapped", "node": "N2_map_PR_to_workflow",
                   "reason": "no PR", "at_ist": "2026-11-26T10:00:00+05:30"}]
        model = self.build({
            "mode": "ingest",
            "nodes": [node("N2_map_PR_to_workflow", 7, status="error",
                           counts={"mapped": False}, error="No PR could be associated")],
            "runs": [{"status": "failed", "run_id": 7, "at_ist": "2026-11-26T10:00:00+05:30",
                      "reason": "pr_unmapped"}],
        }, issues=issues)
        self.assertEqual(model["steps"][0]["issues"], [0])
        self.assertEqual(model["workflows"][0]["issue_count"], 1)
        row = model["issues"]["groups"][0]["rows"][0]
        self.assertEqual(row["attached_by"], "exact")

    def test_resolve_run_dir_accepts_a_directory_or_a_manifest_path(self):
        run_dir = write_run(self.root / "resolve", {"mode": "json", "nodes": [], "runs": []})
        self.assertEqual(report.resolve_run_dir(run_dir), run_dir)
        self.assertEqual(report.resolve_run_dir(run_dir / "manifest.json"), run_dir)
        with self.assertRaises(Exception):
            report.resolve_run_dir(self.root / "nope")

    def test_render_report_tree_renders_every_child_run(self):
        for name in ("a", "b"):
            write_run(self.root / "tree" / name, {"mode": "json", "nodes": [], "runs": []})
        written = report.render_report_tree(self.root / "tree")
        self.assertEqual(len(written), 2)
        for path in written:
            self.assertTrue(path.is_file())

    def test_render_report_tree_rejects_a_folder_with_no_runs(self):
        (self.root / "barren").mkdir()
        with self.assertRaises(ValueError):
            report.render_report_tree(self.root / "barren")


if __name__ == "__main__":
    unittest.main()
