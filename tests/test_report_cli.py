from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from qli_data_fetcher import cli
from qli_data_fetcher.runlog import RunOutput


MANIFEST = {
    "mode": "ingest", "backend": "sqlite", "selected": 1, "processed": 1,
    "created_at_ist": "2026-11-26T10:00:00+05:30",
    "nodes": [{"node": "N1_select_workflows", "run_id": None, "status": "ok",
               "counts": {"selected_runs": 1}, "duration_seconds": 0.5,
               "started_at_ist": "2026-11-26T10:00:01+05:30",
               "finished_at_ist": "2026-11-26T10:00:01+05:30"}],
    "runs": [{"status": "ingested", "run_id": 1, "at_ist": "2026-11-26T10:00:02+05:30"}],
}


def write_run(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    return path


def run_cli(argv):
    """Call main() with stdout/stderr captured, returning (code, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class ReportModeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_report_mode_renders_a_single_run_directory(self):
        run_dir = write_run(self.root / "20261126T100000+0530")
        code, out, _ = run_cli(["--mode", "report", "--manifest", str(run_dir)])
        self.assertEqual(code, 0)
        self.assertTrue((run_dir / "report.html").is_file())
        self.assertIn("Report written:", out)

    def test_report_mode_accepts_a_manifest_file_path(self):
        run_dir = write_run(self.root / "run")
        code, _, _ = run_cli(["--mode", "report",
                              "--manifest", str(run_dir / "manifest.json")])
        self.assertEqual(code, 0)
        self.assertTrue((run_dir / "report.html").is_file())

    def test_report_mode_re_renders_every_run_under_an_output_folder(self):
        output = self.root / "output"
        for name in ("one", "two", "three"):
            write_run(output / name)
        code, out, _ = run_cli(["--mode", "report", "--manifest", str(output)])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Report written:"), 3)
        for name in ("one", "two", "three"):
            self.assertTrue((output / name / "report.html").is_file())

    def test_report_mode_loads_no_settings_and_creates_no_output_directory(self):
        run_dir = write_run(self.root / "run")
        output = self.root / "output"
        output.mkdir()
        # Both would be used by a real run; neither may be touched by a re-render.
        with patch("qli_data_fetcher.cli.Settings.load",
                   side_effect=AssertionError("settings must not be loaded")), \
                patch("qli_data_fetcher.cli.RunOutput",
                      side_effect=AssertionError("no run directory may be created")):
            code, _, _ = run_cli(["--mode", "report", "--manifest", str(run_dir),
                                  "--output-dir", str(output)])
        self.assertEqual(code, 0)
        self.assertEqual(list(output.iterdir()), [])

    def test_report_mode_reports_a_folder_with_no_runs_instead_of_crashing(self):
        barren = self.root / "barren"
        barren.mkdir()
        code, _, err = run_cli(["--mode", "report", "--manifest", str(barren)])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err)

    def test_report_mode_reports_a_path_that_does_not_exist(self):
        code, _, err = run_cli(["--mode", "report", "--manifest", str(self.root / "nope")])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err)

    def test_report_mode_requires_a_manifest(self):
        with self.assertRaises(SystemExit) as caught:
            run_cli(["--mode", "report"])
        self.assertEqual(caught.exception.code, 2)

    def test_report_mode_rejects_work_selectors(self):
        run_dir = write_run(self.root / "run")
        for extra in (["--workflow-id", "1"],
                      ["--all-pending"],
                      ["--start-date", "2026-11-23", "--end-date", "2026-11-24"]):
            with self.subTest(extra=extra):
                with self.assertRaises(SystemExit) as caught:
                    run_cli(["--mode", "report", "--manifest", str(run_dir)] + extra)
                self.assertEqual(caught.exception.code, 2)

    def test_export_json_is_still_rejected_outside_ingest(self):
        run_dir = write_run(self.root / "run")
        with self.assertRaises(SystemExit) as caught:
            run_cli(["--mode", "report", "--manifest", str(run_dir), "--export-json"])
        self.assertEqual(caught.exception.code, 2)


class FinishHookTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def output(self):
        out = RunOutput(self.root)
        self.addCleanup(out.close)
        return out

    def test_finish_writes_the_report_beside_the_manifest(self):
        out = self.output()
        out.finish(mode="json", backend="sqlite", selected=0)
        self.assertTrue((out.path / "manifest.json").is_file())
        self.assertTrue((out.path / "report.html").is_file())
        out.close()
        log = (out.path / "execution.log").read_text(encoding="utf-8")
        self.assertIn("REPORT path=", log)

    def test_finish_still_writes_the_manifest_when_rendering_raises(self):
        out = self.output()
        with patch("qli_data_fetcher.report.render_report",
                   side_effect=RuntimeError("renderer exploded")):
            out.finish(mode="ingest", backend="sqlite", selected=1)
        # The manifest is the artifact that matters; it must survive intact.
        self.assertTrue((out.path / "manifest.json").is_file())
        manifest = json.loads((out.path / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["mode"], "ingest")
        self.assertEqual(manifest["selected"], 1)
        self.assertFalse((out.path / "report.html").exists())
        out.close()
        log = (out.path / "execution.log").read_text(encoding="utf-8")
        self.assertIn("REPORT skipped: RuntimeError: renderer exploded", log)

    def test_a_second_interrupt_during_rendering_is_not_swallowed(self):
        out = self.output()
        with patch("qli_data_fetcher.report.render_report",
                   side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                out.finish(mode="ingest", backend="sqlite")
        self.assertTrue((out.path / "manifest.json").is_file())

    def test_no_report_disables_the_hook(self):
        out = self.output()
        out.report_enabled = False
        out.finish(mode="json", backend="sqlite")
        self.assertTrue((out.path / "manifest.json").is_file())
        self.assertFalse((out.path / "report.html").exists())

    def test_the_cli_flag_is_what_disables_the_hook(self):
        captured = {}

        class FakeOutput:
            def __init__(self, root):
                self.path = Path(root)
                self.report_enabled = True

            def close(self):
                captured["report_enabled"] = self.report_enabled

        with patch("qli_data_fetcher.cli.Settings.load", return_value=object()), \
                patch("qli_data_fetcher.cli.RunOutput", FakeOutput), \
                patch("qli_data_fetcher.cli.execute", return_value=0):
            code, _, _ = run_cli(["--mode", "json", "--workflow-id", "1",
                                  "--no-report", "--output-dir", str(self.root)])
        self.assertEqual(code, 0)
        self.assertFalse(captured["report_enabled"])

    def test_the_hook_is_on_by_default(self):
        captured = {}

        class FakeOutput:
            def __init__(self, root):
                self.path = Path(root)
                self.report_enabled = False

            def close(self):
                captured["report_enabled"] = self.report_enabled

        with patch("qli_data_fetcher.cli.Settings.load", return_value=object()), \
                patch("qli_data_fetcher.cli.RunOutput", FakeOutput), \
                patch("qli_data_fetcher.cli.execute", return_value=0):
            run_cli(["--mode", "json", "--workflow-id", "1", "--output-dir", str(self.root)])
        self.assertTrue(captured["report_enabled"])


if __name__ == "__main__":
    unittest.main()
