from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from qli_data_fetcher import report, report_html


HOSTILE = '</script><img src=x onerror="alert(1)">&<b>\u2192</b>'

MANIFESTS = {
    "json": {
        "mode": "json", "created_at_ist": "2026-11-26T10:00:00+05:30", "selected": 1,
        "nodes": [
            {"node": "N1_select_workflows", "run_id": None, "status": "ok",
             "counts": {"selected_runs": 1, "already_ingested": 0}, "duration_seconds": 0.5,
             "started_at_ist": "2026-11-26T10:00:01+05:30",
             "finished_at_ist": "2026-11-26T10:00:02+05:30"},
            {"node": "N7_export_JSON_if_requested", "run_id": 1, "status": "ok",
             "counts": {"exported": True, "json_file": "workflow_1.json", "qt_logs": "deferred"},
             "duration_seconds": 0.2, "started_at_ist": "2026-11-26T10:00:03+05:30",
             "finished_at_ist": "2026-11-26T10:00:03+05:30"},
        ],
        "runs": [{"status": "json_exported", "run_id": 1, "at_ist": "2026-11-26T10:00:03+05:30",
                  "file": "workflow_1.json"}],
        "json_files": ["workflow_1.json"],
    },
    "ingest": {
        "mode": "ingest", "backend": "sqlite", "selected": 2, "processed": 1, "failed": 1,
        "created_at_ist": "2026-11-26T10:00:00+05:30",
        "nodes": [
            {"node": "N5_parallel_LAVA_XMLRPC_enrichment", "run_id": 1, "status": "ok",
             "counts": {"requested_jobs": 2, "successful_jobs": 2, "failed_jobs": 0,
                        "timing_jobs": 2, "median_seconds": 3.0, "p95_seconds": 9.0,
                        "max_seconds": 9.0,
                        "slowest_jobs": [{"job_id": 10, "seconds": 9.0}]},
             "lava_rpc": {"requests": 2, "subcalls": 6, "fallbacks": 1},
             "duration_seconds": 12.0, "started_at_ist": "2026-11-26T10:00:01+05:30",
             "finished_at_ist": "2026-11-26T10:00:13+05:30"},
            {"node": "N8_fetch_Qt_logs", "run_id": 1, "status": "ok",
             "counts": {"jobs": 2, "errors": 0, "timing_jobs": 2, "median_seconds": 1.0,
                        "p95_seconds": 2.0, "max_seconds": 2.0,
                        "slowest_jobs": [{"job_id": 10, "seconds": 2.0}]},
             "duration_seconds": 4.0, "started_at_ist": "2026-11-26T10:00:13+05:30",
             "finished_at_ist": "2026-11-26T10:00:17+05:30"},
            {"node": "N9_write_workflow_transaction", "run_id": 1, "status": "ok",
             "counts": {"backend": "sqlite", "distros": 1, "cells": 2, "jobs": 2,
                        "qt_log_jobs": 2},
             "duration_seconds": 0.3, "started_at_ist": "2026-11-26T10:00:17+05:30",
             "finished_at_ist": "2026-11-26T10:00:17+05:30"},
            {"node": "N8_block_write_for_incomplete_workflow", "run_id": 2, "status": "blocked",
             "counts": {"database_write": False, "reason": "incomplete_distro_data"},
             "duration_seconds": 0.0, "started_at_ist": "2026-11-26T10:00:18+05:30",
             "finished_at_ist": "2026-11-26T10:00:18+05:30"},
        ],
        "runs": [
            {"status": "ingested", "run_id": 1, "at_ist": "2026-11-26T10:00:17+05:30"},
            {"status": "failed", "run_id": 2, "at_ist": "2026-11-26T10:00:18+05:30",
             "reason": "incomplete_distro_data"},
        ],
    },
    "logs-only": {
        "mode": "logs-only", "backend": "sqlite", "jobs_selected": 3, "jobs_written": 2,
        "jobs_skipped": 1, "errors": 0, "created_at_ist": "2026-11-26T10:00:00+05:30",
        "nodes": [
            {"node": "N2_select_unlogged_jobs", "run_id": None, "status": "ok",
             "counts": {"selected_jobs": 3}, "duration_seconds": 0.1,
             "started_at_ist": "2026-11-26T10:00:01+05:30",
             "finished_at_ist": "2026-11-26T10:00:01+05:30"},
            {"node": "N3_fetch_and_store_Qt_logs", "run_id": 0, "status": "ok",
             "counts": {"jobs": 2, "errors": 0, "skipped": 1}, "duration_seconds": 5.0,
             "started_at_ist": "2026-11-26T10:00:01+05:30",
             "finished_at_ist": "2026-11-26T10:00:06+05:30"},
        ],
        "runs": [{"status": "logs_fetched", "run_id": 0, "at_ist": "2026-11-26T10:00:06+05:30"}],
    },
    "cleanup": {
        "mode": "cleanup", "backend": "sqlite", "executed": True,
        "created_at_ist": "2026-11-26T10:00:00+05:30",
        "cleanup": {"deleted": True, "workflow_run": 2, "lava_job": 5},
        "nodes": [
            {"node": "N1_cleanup_dry_run", "run_id": None, "status": "ok",
             "counts": {"workflow_run": 2, "lava_job": 5},
             "blocked_runs_by_axiom_fk": [111], "retained_jobs": [222, 333],
             "duration_seconds": 0.4, "started_at_ist": "2026-11-26T10:00:01+05:30",
             "finished_at_ist": "2026-11-26T10:00:01+05:30"},
            {"node": "N2_execute_confirmed_cleanup", "run_id": None, "status": "ok",
             "counts": [444, 555], "result": {"deleted": True},
             "duration_seconds": 1.0, "started_at_ist": "2026-11-26T10:00:02+05:30",
             "finished_at_ist": "2026-11-26T10:00:03+05:30"},
        ],
        "runs": [],
    },
    "interrupted": {
        "mode": "ingest", "backend": "sqlite", "interrupted": True,
        "created_at_ist": "2026-11-26T10:00:00+05:30",
        "nodes": [{"node": "N1_select_workflows", "run_id": None, "status": "ok",
                   "counts": {"selected_runs": 197}, "duration_seconds": 6.5,
                   "started_at_ist": "2026-11-26T10:00:01+05:30",
                   "finished_at_ist": "2026-11-26T10:00:07+05:30"}],
        "runs": [{"status": "interrupted", "run_id": None,
                  "at_ist": "2026-11-26T10:05:00+05:30"}],
    },
    "errored": {
        "mode": "ingest", "backend": "mysql", "error": "RuntimeError: destination unreachable",
        "created_at_ist": "2026-11-26T10:00:00+05:30",
        "nodes": [{"node": "N0_destination_schema_preflight", "run_id": None, "status": "error",
                   "counts": {"backend": "mysql"}, "error": "RuntimeError: nope",
                   "duration_seconds": 0.1, "started_at_ist": "2026-11-26T10:00:01+05:30",
                   "finished_at_ist": "2026-11-26T10:00:01+05:30"}],
        "runs": [],
    },
    "empty": {},
    "garbage": {"nodes": "not-a-list", "runs": 7, "json_files": "nope", "mode": 42},
}


class ReportRenderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def render(self, manifest, name="run", extra_files=None):
        run_dir = self.root / name
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        for filename, payload in (extra_files or {}).items():
            (run_dir / filename).write_text(payload, encoding="utf-8")
        path = report.render_report(run_dir)
        return path, path.read_text(encoding="utf-8")

    def data_block(self, html):
        match = re.search(
            r'<script type="application/json" id="report-data">(.*?)</script>', html, re.S)
        assert match is not None, "the page has no data block"
        return match.group(1)

    def test_every_manifest_shape_renders_without_raising(self):
        for name, manifest in MANIFESTS.items():
            with self.subTest(shape=name):
                path, html = self.render(manifest, name=name)
                self.assertTrue(path.is_file())
                self.assertGreater(len(html), 2000)
                self.assertIn("<!DOCTYPE html>", html)

    def test_the_page_is_self_contained(self):
        _, html = self.render(MANIFESTS["ingest"])
        self.assertNotIn("<script src", html)
        self.assertNotIn("<link", html)
        self.assertNotIn("http://fonts", html)
        self.assertNotIn("cdn", html.lower().replace("cdnjs", ""))
        # Exactly the data block and the behaviour block.
        self.assertEqual(html.count("<script"), 2)
        self.assertEqual(html.count("</script>"), 2)

    def test_no_template_token_survives_substitution(self):
        _, html = self.render(MANIFESTS["ingest"])
        leftover = re.findall(r"__[A-Z][A-Z0-9_]*__", html)
        self.assertEqual(leftover, [])

    def test_hostile_text_cannot_break_out_of_the_data_block(self):
        manifest = {
            "mode": HOSTILE, "backend": HOSTILE, "created_at_ist": "2026-11-26T10:00:00+05:30",
            "nodes": [{"node": HOSTILE, "run_id": 1, "status": "error",
                       "counts": {HOSTILE: HOSTILE}, "error": HOSTILE,
                       "duration_seconds": 1.0,
                       "started_at_ist": "2026-11-26T10:00:01+05:30",
                       "finished_at_ist": "2026-11-26T10:00:02+05:30"}],
            "runs": [{"status": HOSTILE, "run_id": 1, "at_ist": "2026-11-26T10:00:02+05:30",
                      "reason": HOSTILE}],
        }
        issues = json.dumps({"run_id": 1, "category": HOSTILE, "node": HOSTILE,
                             "reason": HOSTILE, "at_ist": "2026-11-26T10:00:02+05:30"}) + "\n"
        _, html = self.render(manifest, name="hostile",
                              extra_files={"failed_corrupted_workflows.jsonl": issues})
        # No raw form of the payload survives anywhere on the page: the data
        # block escapes the angle brackets, the subtitle HTML-escapes them.
        self.assertNotIn("<img", html)
        self.assertNotIn('onerror="alert', html)
        self.assertNotIn("<b>", html)
        # Only the real script tags close, so the payload never ended the block.
        self.assertEqual(html.count("</script>"), 2)
        # The payload is still present, escaped, so nothing was silently dropped.
        self.assertIn("\\u003c/script\\u003e", html)
        self.assertIn("onerror=\\\"alert(1)\\\"", html)

    def test_a_hostile_url_is_not_turned_into_a_link(self):
        payload = {
            "workflow": {"run_id": 5, "workflow_file": "test-pr.yml"},
            "pull_request": {"pr_number": 1, "pr_title": "t",
                             "pr_url": "javascript:alert(1)"},
        }
        run_dir = self.root / "badurl"
        run_dir.mkdir()
        (run_dir / "manifest.json").write_text(json.dumps(
            {"mode": "ingest", "nodes": [], "runs": [], "json_files": ["workflow_5.json"]}),
            encoding="utf-8")
        (run_dir / "workflow_5.json").write_text(json.dumps(payload), encoding="utf-8")
        model = report.build_report_model(run_dir)
        # The model carries it; the page's scheme allowlist is what refuses it,
        # so assert the allowlist exists and would reject this scheme.
        self.assertEqual(model["workflow_details"][0]["pr_url"], "javascript:alert(1)")
        self.assertIn('/^(https?:\\/\\/', report_html.JS)

    def test_the_data_block_holds_valid_json(self):
        _, html = self.render(MANIFESTS["ingest"])
        decoded = json.loads(self.data_block(html))
        self.assertEqual(decoded["schema_version"], report.SCHEMA_VERSION)
        self.assertEqual(decoded["mode"], "ingest")
        self.assertEqual(len(decoded["steps"]), 4)

    def test_nan_and_infinity_never_reach_the_page(self):
        manifest = {
            "mode": "ingest", "nodes": [
                {"node": "N5_parallel_LAVA_XMLRPC_enrichment", "run_id": 1, "status": "ok",
                 "counts": {"median_seconds": float("nan"), "max_seconds": float("inf")},
                 "duration_seconds": 1.0,
                 "started_at_ist": "2026-11-26T10:00:01+05:30",
                 "finished_at_ist": "2026-11-26T10:00:02+05:30"}],
            "runs": [],
        }
        _, html = self.render(manifest, name="nonfinite")
        # Scoped to the data block: the shipped JS legitimately contains the
        # words Infinity and isNaN, so searching the whole page proves nothing.
        payload = self.data_block(html)
        self.assertNotIn("NaN", payload)
        self.assertNotIn("Infinity", payload)
        counts = json.loads(payload)["steps"][0]["metrics"]
        values = {m["key"]: m["value"] for m in counts}
        self.assertIsNone(values["median_seconds"])
        self.assertIsNone(values["max_seconds"])

    def test_a_broken_model_still_leaves_a_readable_page_behind(self):
        run_dir = self.root / "brokenmodel"
        run_dir.mkdir()
        (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
        original = report.build_report_model
        def explode(*_args, **_kwargs):
            raise RuntimeError("boom")

        report.build_report_model = explode
        try:
            path = report.render_report(run_dir)
        finally:
            report.build_report_model = original
        html = path.read_text(encoding="utf-8")
        self.assertTrue(path.is_file())
        self.assertIn("RuntimeError", html)
        self.assertIn("<!DOCTYPE html>", html)

    def test_rendering_twice_overwrites_rather_than_accumulates(self):
        path, _ = self.render(MANIFESTS["ingest"], name="twice")
        again = report.render_report(path.parent)
        self.assertEqual(path, again)
        self.assertEqual(len(list(path.parent.glob("report*.html"))), 1)

    def test_every_status_used_by_the_model_has_a_colour(self):
        statuses = ("ok", "error", "partial", "blocked", "incomplete",
                    "skipped_already_ingested", "ingested", "failed", "already_ingested",
                    "partial_data", "interrupted")
        for status in statuses:
            with self.subTest(status=status):
                self.assertIn(".pill.%s" % status, report_html.CSS)

    def test_the_log_tab_shows_execution_log_when_one_exists(self):
        log = ("2026-11-26 10:00:01 INFO NODE START name=N1_select_workflows run_id=-\n"
               "2026-11-26 10:00:02 ERROR NODE ERROR name=N1_select_workflows run_id=-\n"
               "Traceback (most recent call last):\n"
               "  File \"x.py\", line 1, in <module>\n"
               "2026-11-26 10:00:02 INFO NODE END name=N1_select_workflows run_id=- status=ok\n")
        run_dir = self.root / "withlog"
        run_dir.mkdir()
        (run_dir / "manifest.json").write_text(json.dumps(MANIFESTS["json"]), encoding="utf-8")
        (run_dir / "execution.log").write_text(log, encoding="utf-8")
        model = report.build_report_model(run_dir)
        self.assertEqual(model["logs"]["total"], 3)
        levels = [record["level"] for record in model["logs"]["records"]]
        self.assertEqual(levels, ["INFO", "ERROR", "INFO"])
        # The traceback continuation belongs to the record above it.
        self.assertIn("Traceback", model["logs"]["records"][1]["msg"])
        # And those lines attach to the step they were emitted inside.
        self.assertTrue(model["steps"][0]["log"])

    def test_render_html_is_a_pure_function_of_the_model(self):
        model = report.build_report_model(
            self.root, manifest={"mode": "json", "nodes": [], "runs": [],
                                 "created_at_ist": "2026-11-26T10:00:00+05:30"})
        first = report_html.render_html(model)
        second = report_html.render_html(model)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
