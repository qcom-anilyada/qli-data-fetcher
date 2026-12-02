from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter


IST = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")


class RunOutput:
    def __init__(self, root: Path):
        stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S%z")
        path = root / stamp
        suffix = 1
        while path.exists():
            path = root / f"{stamp}_{suffix}"
            suffix += 1
        path.mkdir(parents=True, exist_ok=False)
        self.path = path
        self.manifest: dict = {"created_at_ist": datetime.now(IST).isoformat(), "runs": [], "nodes": []}
        self.logger = logging.getLogger(f"qli_data_fetcher.run.{stamp}.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
        file_handler = logging.FileHandler(path / "execution.log", encoding="utf-8")
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        self.logger.addHandler(file_handler)
        self.logger.addHandler(stream_handler)
        self.failure_file = path / "failed_corrupted_workflows.jsonl"
        self.report_enabled = True
        # Set by the pipeline once a destination exists. node() is the one hook
        # that wraps every unit of work in every mode, so attaching the tracker
        # here is what keeps sync_progress current without a second call site
        # per step. None means nothing is being tracked.
        self.tracker = None

    @contextmanager
    def node(self, name: str, run_id: int | None = None):
        started = perf_counter()
        if self.tracker is not None:
            self.tracker.step(name, run_id)
        self.logger.info("NODE START name=%s run_id=%s", name, run_id if run_id is not None else "-")
        entry = {"node": name, "run_id": run_id, "status": "ok", "started_at_ist": datetime.now(IST).isoformat()}
        try:
            yield entry
        except Exception as exc:
            entry["status"] = "error"
            entry["error"] = f"{type(exc).__name__}: {exc}"
            self.logger.exception("NODE ERROR name=%s run_id=%s", name, run_id)
            raise
        finally:
            entry["duration_seconds"] = round(perf_counter() - started, 3)
            entry["finished_at_ist"] = datetime.now(IST).isoformat()
            self.manifest["nodes"].append(entry)
            self.logger.info("NODE END name=%s run_id=%s status=%s duration=%.3fs counts=%s",
                             name, run_id if run_id is not None else "-", entry["status"],
                             entry["duration_seconds"], entry.get("counts", {}))

    def event(self, status: str, run_id: int | None, **details):
        record = {"status": status, "run_id": run_id, "at_ist": datetime.now(IST).isoformat(), **details}
        self.manifest["runs"].append(record)
        self.logger.info("RUN status=%s run_id=%s details=%s", status, run_id if run_id is not None else "-", details)

    def failure(self, run_id: int, workflow_file: str | None, category: str, node: str, reason: str, **details):
        record = {"run_id": run_id, "workflow_file": workflow_file, "category": category,
                  "node": node, "reason": str(reason), "at_ist": datetime.now(IST).isoformat(), **details}
        with self.failure_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self.logger.error("WORKFLOW ISSUE run_id=%s category=%s node=%s reason=%s", run_id, category, node, reason)

    def write_workflow_json(self, run_id: int, payload: dict) -> str:
        filename = f"workflow_{int(run_id)}.json"
        path = self.path / filename
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        files = self.manifest.setdefault("json_files", [])
        if filename not in files:
            files.append(filename)
        return filename

    def finish(self, **fields):
        self.manifest.update(fields)
        manifest_path = self.path / "manifest.json"
        manifest_path.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        self.logger.info("MANIFEST path=%s", manifest_path)
        for handler in list(self.logger.handlers):
            handler.flush()
        # Rendered last, once the manifest is on disk and the log is flushed, so
        # the report reads a complete run and a fault in the renderer can never
        # cost manifest.json. Exception rather than BaseException, so a second
        # Ctrl-C during rendering still escapes.
        if self.report_enabled:
            try:
                from . import report
                self.logger.info("REPORT path=%s",
                                 report.render_report(self.path, manifest=self.manifest))
            except Exception as exc:
                self.logger.warning("REPORT skipped: %s: %s", type(exc).__name__, exc)
            for handler in list(self.logger.handlers):
                handler.flush()

    def close(self):
        for handler in list(self.logger.handlers):
            handler.close()
            self.logger.removeHandler(handler)

