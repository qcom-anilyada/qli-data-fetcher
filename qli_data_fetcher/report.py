"""Build the per-run HTML tracking report.

This module is a pure reader: it never touches the pipeline, the database, or the
network. It reads the files a run already writes (``manifest.json``,
``execution.log``, ``failed_corrupted_workflows.jsonl``, ``workflow_<id>.json``)
and turns them into a single self-contained ``report.html``.

It deliberately imports nothing from this package. ``runlog`` imports it and
``pipeline`` imports ``runlog``, so any package-level import here would be a
cycle. The small amount of duplicated maths (see ``_percentiles``) is the price
of that, and a test asserts it stays in agreement with ``pipeline``.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median


IST = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")

SCHEMA_VERSION = 1

# Display caps. The rule throughout: cap the rows that get rendered, never the
# numbers that get reported. Every cap below is published in model["limits"] and
# shown in the report, so a truncation is always visible.
ISSUE_ROWS_CAP = 300            # per issue category
STEP_LOG_LINES_CAP = 200        # log lines attached to one step
LOG_RECORD_CAP = 5000           # records in the raw log tab
LOG_HEAD_KEEP = 2000            # ... kept from the start when capping
WORKFLOW_JOBS_CAP = 200         # LAVA job rows per workflow
WORKFLOW_FILE_CAP = 1000        # workflow_<id>.json files read
SLOWEST_JOBS_CAP = 50           # rows in the slowest-jobs table
GANTT_LANE_CAP = 200            # lanes in the timeline chart
MAX_WORKFLOW_FILE_BYTES = 64 * 1024 * 1024

# Statuses that end a workflow's journey through the pipeline. "json_exported"
# is deliberately absent: it is a flag on an otherwise ongoing run, so a
# successful --export-json ingest emits both it and "ingested" for one run id.
TERMINAL_EVENTS = ("ingested", "failed", "partial_data", "already_ingested",
                   "skipped_in_progress")

KNOWN_NODE_KEYS = frozenset((
    "node", "run_id", "status", "started_at_ist", "finished_at_ist",
    "duration_seconds", "counts", "error",
))

LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (DEBUG|INFO|WARNING|ERROR|CRITICAL) (.*)$"
)
NODE_START_RE = re.compile(r"^NODE START name=(\S+) run_id=(\S+)")
NODE_END_RE = re.compile(r"^NODE END name=(\S+) run_id=(\S+)")


# --------------------------------------------------------------------------
# Step catalogue: what each pipeline step is for, and what its counts mean.
# Keys are the node names used in pipeline.py. Unknown names fall back to a
# generic rendering, so a step added later still appears in the report.
# --------------------------------------------------------------------------

STEP_PURPOSE = {
    "N0_destination_schema_preflight":
        "Check the destination database has the schema this run needs.",
    "N1_select_workflows":
        "Decide which workflow runs this run will process, and drop the ones already "
        "ingested or still running on GitHub.",
    "N2_resolve_PR_associations":
        "Map every selected workflow run to the pull request that triggered it.",
    "N2_map_PR_to_workflow":
        "Confirm this workflow run has a pull request to attach its results to.",
    "N3_fetch_distro_summaries":
        "Download the GitHub Actions summary and parse the per-distro result matrix.",
    "N4_build_unique_LAVA_job_worklist":
        "Collect the distinct LAVA job ids the matrix refers to.",
    "N5_parallel_LAVA_XMLRPC_enrichment":
        "Fetch every LAVA job over XML-RPC, in parallel.",
    "N6_resolve_matrix_cell_identifiers":
        "Match each matrix cell to a specific LAVA job, suite and test case.",
    "N7_export_JSON_if_requested":
        "Write the workflow_<id>.json snapshot, before any database transaction starts.",
    "N8_block_write_for_incomplete_workflow":
        "Refuse the database write: the distro summary data was incomplete.",
    "N8_block_write_for_missing_LAVA_job_data":
        "Refuse the database write: LAVA job data required by the matrix was unavailable.",
    "N8_fetch_Qt_logs":
        "Download and parse the Qt test log for each LAVA job the matrix actually used.",
    "N9_write_workflow_transaction":
        "Write the workflow, matrix, jobs and logs to the destination in one transaction.",
    "N1_read_JSON_manifest":
        "Read a previous run's JSON export to decide which jobs still need Qt logs.",
    "N2_select_unlogged_jobs":
        "Find jobs in the database that have no Qt log row yet.",
    "N3_fetch_and_store_Qt_logs":
        "Fetch and store the Qt logs for the selected jobs.",
    "N0_cleanup_preflight":
        "Work out which workflow runs the cleanup would touch.",
    "N1_cleanup_dry_run":
        "Count what would be deleted, and what is retained or blocked from deletion.",
    "N2_execute_confirmed_cleanup":
        "Delete the confirmed rows.",
}

COUNT_LABELS = {
    "already_ingested": "already in the destination, skipped",
    "backend": "destination",
    "candidate_jobs": "extra candidate jobs",
    "cells": "matrix cells",
    "database_write": "database write",
    "deleted_run_ids": "workflow runs deleted",
    "direct_jobs": "jobs named directly by a cell",
    "distros": "distros",
    "errors": "errors",
    "exported": "JSON snapshot written",
    "failed_jobs": "jobs that failed to fetch",
    "in_progress": "still running on GitHub, skipped",
    "jobs": "jobs",
    "jobs_pending": "jobs awaiting logs",
    "jobs_selected": "jobs selected",
    "jobs_used": "jobs actually used by the matrix",
    "json_file": "snapshot file",
    "known_issue_url": "known_issue_url column",
    "logs_skipped_boot_only": "log downloads skipped (boot-only jobs)",
    "mapped": "runs mapped to a pull request",
    "max_seconds": "slowest fetch (s)",
    "median_seconds": "median fetch (s)",
    "missing_data_reasons": "missing data reasons",
    "p95_seconds": "95th percentile fetch (s)",
    "qt_log_jobs": "jobs with Qt logs stored",
    "qt_log_jobs_deferred": "jobs deferred for Qt logs",
    "qt_logs": "Qt logs",
    "reason": "reason",
    "required_jobs_unavailable": "required jobs unavailable",
    "resolved_testcases": "cells resolved to a test case",
    "runs": "runs",
    "runs_selected": "runs selected",
    "schema_ready": "schema ready",
    "selected_runs": "workflow runs selected",
    "selected_workflows": "workflows selected",
    "skipped": "skipped",
    "slowest_jobs": "slowest jobs",
    "sources": "cells by source",
    "successful_jobs": "jobs fetched successfully",
    "timing_jobs": "jobs timed",
    "unique_jobs": "distinct LAVA jobs",
    "unmapped": "runs with no pull request",
    "unresolved_cells": "cells left unresolved",
    "workers": "parallel workers",
    "written": "logs written",
    "_value": "value",
    "_items": "items",
}

# Per-step label overrides, where a shared count key means something narrower.
COUNT_LABEL_OVERRIDES = {
    "N2_map_PR_to_workflow": {"mapped": "pull request found"},
    "N5_parallel_LAVA_XMLRPC_enrichment": {"requested_jobs": "jobs requested"},
    "N8_fetch_Qt_logs": {"jobs": "jobs with a log fetched", "errors": "log fetches that failed"},
    "N9_write_workflow_transaction": {"jobs": "jobs written"},
    "N2_execute_confirmed_cleanup": {"_items": "workflow runs deleted"},
}

EXTRA_LABELS = {
    "lava_rpc": "LAVA XML-RPC call counters",
    "blocked_runs_by_axiom_fk": "runs blocked by premerge_axiom_result references",
    "retained_jobs": "jobs retained (shared or referenced elsewhere)",
    "result": "cleanup result",
}

# Expected step sequence per mode, used for the progress strip. "workflow"
# scope steps repeat once per selected run; "alternate" steps only happen on a
# particular outcome, so their absence is normal rather than a gap.
EXPECTED_STEPS = {
    "json": [
        ("N1_select_workflows", "run", False),
        ("N2_resolve_PR_associations", "run", False),
        ("N2_map_PR_to_workflow", "workflow", False),
        ("N3_fetch_distro_summaries", "workflow", False),
        ("N4_build_unique_LAVA_job_worklist", "workflow", False),
        ("N5_parallel_LAVA_XMLRPC_enrichment", "workflow", False),
        ("N6_resolve_matrix_cell_identifiers", "workflow", False),
        ("N7_export_JSON_if_requested", "workflow", False),
    ],
    "ingest": [
        ("N0_destination_schema_preflight", "run", False),
        ("N1_select_workflows", "run", False),
        ("N2_resolve_PR_associations", "run", False),
        ("N2_map_PR_to_workflow", "workflow", False),
        ("N3_fetch_distro_summaries", "workflow", False),
        ("N4_build_unique_LAVA_job_worklist", "workflow", False),
        ("N5_parallel_LAVA_XMLRPC_enrichment", "workflow", False),
        ("N6_resolve_matrix_cell_identifiers", "workflow", False),
        ("N7_export_JSON_if_requested", "workflow", False),
        ("N8_block_write_for_incomplete_workflow", "workflow", True),
        ("N8_block_write_for_missing_LAVA_job_data", "workflow", True),
        ("N8_fetch_Qt_logs", "workflow", False),
        ("N9_write_workflow_transaction", "workflow", False),
    ],
    "logs-only": [
        ("N1_read_JSON_manifest", "run", True),
        ("N2_select_unlogged_jobs", "run", False),
        ("N3_fetch_and_store_Qt_logs", "run", False),
    ],
    "cleanup": [
        ("N0_cleanup_preflight", "run", False),
        ("N1_cleanup_dry_run", "run", False),
        ("N2_execute_confirmed_cleanup", "run", True),
    ],
}

STATUS_ORDER = ("error", "blocked", "partial", "incomplete", "skipped_already_ingested", "ok")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _parse_ist(value):
    """Parse an ISO timestamp to a POSIX float, or return None.

    Python 3.8's fromisoformat rejects a trailing "Z", which GitHub timestamps
    inside workflow_<id>.json use, so normalise that first.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.timestamp()


def _is_number(value):
    """True for real numbers only. bool is an int in Python, and must not count."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _dict_at(mapping: dict, key: str) -> dict:
    """mapping[key] when it is a dict, else an empty dict."""
    value = mapping.get(key)
    return value if isinstance(value, dict) else {}


def _list_at(mapping: dict, key: str) -> list:
    """mapping[key] when it is a list, else an empty list."""
    value = mapping.get(key)
    return value if isinstance(value, list) else []


def _jsonable(value, depth=0):
    """Reduce a value to something json.dumps accepts without a default hook."""
    if depth > 12:
        return str(value)
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_jsonable(v, depth + 1) for v in items]
    return str(value)


def _jsonable_dict(mapping: dict) -> dict:
    """_jsonable over a dict, declared as a dict so callers can index it."""
    value = _jsonable(mapping)
    return value if isinstance(value, dict) else {}


def _percentiles(seconds):
    """Median / p95 / max over a list of durations.

    Mirrors pipeline._duration_summary so the report agrees with the numbers
    already stored in the manifest. Kept duplicated to avoid an import cycle.
    """
    values = sorted(float(s) for s in seconds if _is_number(s))
    if not values:
        return {"count": 0, "median_seconds": 0.0, "p95_seconds": 0.0, "max_seconds": 0.0}
    p95_index = max(0, math.ceil(len(values) * 0.95) - 1)
    return {
        "count": len(values),
        "median_seconds": round(median(values), 3),
        "p95_seconds": round(values[p95_index], 3),
        "max_seconds": round(values[-1], 3),
    }


def _coerce_counts(value):
    """Normalise a node's "counts" into a dict, reporting what it really was.

    Counts is a dict almost everywhere, a plain list in the cleanup execute step
    (pipeline.py sets it to deleted_run_ids), and absent on some steps.
    """
    if isinstance(value, dict):
        return dict(value), "dict"
    if isinstance(value, (list, tuple)):
        return {"_items": list(value)}, "list"
    if value is None:
        return {}, "absent"
    return {"_value": value}, "scalar"


def _label_for(node_name, key):
    override = COUNT_LABEL_OVERRIDES.get(node_name, {})
    if key in override:
        return override[key]
    return COUNT_LABELS.get(key, key.replace("_", " "))


def _metric_entries(node_name, counts):
    """Turn a counts dict into typed, labelled rows the page can render."""
    entries = []
    for key, value in counts.items():
        label = _label_for(node_name, key)
        if isinstance(value, bool):
            kind = "bool"
            payload = value
        elif _is_number(value) or value is None or isinstance(value, str):
            kind = "scalar"
            payload = value
        elif isinstance(value, dict):
            kind = "map"
            payload = [[str(k), _jsonable(v)] for k, v in value.items()]
        elif isinstance(value, (list, tuple)):
            items = list(value)
            if items and all(isinstance(i, dict) for i in items):
                columns = []
                for item in items:
                    for column in item.keys():
                        if column not in columns:
                            columns.append(str(column))
                kind = "table"
                payload = {"columns": columns,
                           "rows": [[_jsonable(i.get(c)) for c in columns] for i in items]}
            else:
                kind = "list"
                payload = [_jsonable(i) for i in items]
        else:
            kind = "scalar"
            payload = str(value)
        entries.append({"key": key, "label": label, "kind": kind, "value": payload})
    return entries


def _headline(node_name, counts):
    """Pick up to three numbers worth showing on a collapsed step header."""
    preferred = (
        "selected_runs", "distros", "cells", "unique_jobs", "requested_jobs",
        "successful_jobs", "jobs", "jobs_used", "resolved_testcases",
        "jobs_pending", "jobs_selected", "written", "selected_workflows",
        "p95_seconds", "errors", "failed_jobs", "unresolved_cells", "unmapped",
    )
    chosen = []
    for key in preferred:
        if key in counts and _is_number(counts[key]):
            chosen.append({"label": _label_for(node_name, key), "value": counts[key]})
        if len(chosen) == 3:
            break
    return chosen


def _decisions(node_name, status, counts, extra):
    """What this step decided, in words. The "why was it skipped" column."""
    out = []

    def say(text, detail=None):
        out.append({"text": text, "detail": detail})

    if status == "blocked":
        say("Database write refused for this workflow.",
            counts.get("reason") or "required data was missing")
    if status == "skipped_already_ingested":
        say("Already present in the destination; nothing was written.")
    if status == "partial":
        say("Accepted partial data and carried on.",
            ", ".join(str(r) for r in counts.get("missing_data_reasons", [])) or None)

    if node_name == "N1_select_workflows" and _is_number(counts.get("selected_runs")):
        say("%d workflow run(s) selected for processing." % counts["selected_runs"])
    if node_name == "N1_cleanup_dry_run":
        say("Dry run only. Nothing was deleted; rerun with --confirm-delete to execute.")
    if node_name == "N2_execute_confirmed_cleanup" and isinstance(counts.get("_items"), list):
        say("%d workflow run(s) deleted." % len(counts["_items"]))

    pairs = (
        ("already_ingested", "workflow run(s) skipped as already ingested."),
        ("in_progress", "workflow run(s) skipped as still running; a later run picks them up."),
        ("unmapped", "workflow run(s) had no pull request."),
        ("candidate_jobs", "extra candidate LAVA job(s) had to be probed."),
        ("failed_jobs", "LAVA job(s) could not be fetched."),
        ("unresolved_cells", "matrix cell(s) could not be matched to a LAVA job."),
        ("errors", "error(s) while fetching logs."),
        ("skipped", "job(s) skipped because a log row already existed."),
    )
    for key, phrase in pairs:
        value = counts.get(key)
        if _is_number(value) and value > 0:
            say("%d %s" % (value, phrase))

    if counts.get("mapped") is False:
        say("No pull request could be associated with this workflow run.")
    if counts.get("exported") is False:
        say("JSON snapshot not written (not requested).")
    if counts.get("database_write") is False:
        say("No rows were written to the destination.")

    required = counts.get("required_jobs_unavailable")
    if isinstance(required, (list, tuple)) and required:
        say("%d required LAVA job(s) unavailable." % len(required),
            ", ".join(str(j) for j in list(required)[:20]))

    blocked = extra.get("blocked_runs_by_axiom_fk")
    if isinstance(blocked, (list, tuple)) and blocked:
        say("%d run(s) cannot be deleted: referenced by premerge_axiom_result." % len(blocked))
    retained = extra.get("retained_jobs")
    if isinstance(retained, (list, tuple)) and retained:
        say("%d job(s) retained: shared with another workflow or referenced by test_analysis."
            % len(retained))
    return out


def _reason_pattern(reason):
    """Fold a reason string into a pattern so near-identical issues group."""
    text = str(reason or "")
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\[[#,\s]*\]", "[...]", text)
    return text.strip()[:400]


# --------------------------------------------------------------------------
# Reading the run directory
# --------------------------------------------------------------------------

def _read_manifest(run_dir, warnings):
    path = run_dir / "manifest.json"
    if not path.is_file():
        warnings.append("manifest.json is missing from %s; the report shows only what "
                        "could be recovered from the other files." % run_dir.name)
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        warnings.append("manifest.json could not be parsed (%s: %s)." % (type(exc).__name__, exc))
        return {}
    if not isinstance(loaded, dict):
        warnings.append("manifest.json does not contain an object; ignoring it.")
        return {}
    return loaded


def _read_issues(run_dir, warnings):
    path = run_dir / "failed_corrupted_workflows.jsonl"
    if not path.is_file():
        return [], False
    records = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        warnings.append("failed_corrupted_workflows.jsonl could not be read (%s)." % exc)
        return [], True
    bad = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            bad += 1
            records.append({"category": "_unparseable", "reason": line[:500],
                            "run_id": None, "node": None, "workflow_file": None})
            continue
        if isinstance(record, dict):
            # json.loads accepts the NaN and Infinity literals; json.dumps with
            # allow_nan=False does not, so normalise on the way in.
            records.append(_jsonable_dict(record))
        else:
            bad += 1
    if bad:
        warnings.append("%d line(s) in failed_corrupted_workflows.jsonl could not be parsed."
                        % bad)
    return records, True


def _parse_log(run_dir, warnings):
    """Parse execution.log into records, keeping continuation lines together."""
    path = run_dir / "execution.log"
    if not path.is_file():
        return [], 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        warnings.append("execution.log could not be read (%s)." % exc)
        return [], 0
    records = []
    for line in text.splitlines():
        match = LOG_LINE_RE.match(line)
        if match:
            records.append({"ts": match.group(1), "level": match.group(2), "msg": match.group(3)})
        elif records:
            # logger.exception writes multi-line tracebacks; keep them with their record.
            records[-1]["msg"] = records[-1]["msg"] + "\n" + line
        elif line.strip():
            records.append({"ts": "", "level": "INFO", "msg": line})
    return records, len(records)


def _log_spans(records):
    """Locate the NODE START/END pair for each step, in log order."""
    spans = {}
    stack = []
    for index, record in enumerate(records):
        message = record["msg"]
        start = NODE_START_RE.match(message)
        if start:
            stack.append((start.group(1), start.group(2), index))
            continue
        end = NODE_END_RE.match(message)
        if end:
            key = (end.group(1), end.group(2))
            for position in range(len(stack) - 1, -1, -1):
                if (stack[position][0], stack[position][1]) == key:
                    _, _, start_index = stack.pop(position)
                    spans.setdefault(key, []).append((start_index, index))
                    break
    return spans


def _workflow_file_summary(path, warnings):
    """Extract the small, displayable part of a workflow_<id>.json.

    These files reach well over a megabyte each, so cells, test cases and log
    bodies are deliberately left out; the report links to the file instead.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > MAX_WORKFLOW_FILE_BYTES:
        warnings.append("%s is %.1f MB and was not summarised." % (path.name, size / 1048576.0))
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        warnings.append("%s could not be parsed (%s)." % (path.name, exc))
        return None
    if not isinstance(loaded, dict):
        return None
    data = _jsonable_dict(loaded)

    workflow = _dict_at(data, "workflow")
    pr = _dict_at(data, "pull_request")
    distros = _list_at(data, "distros")
    jobs = _list_at(data, "lava_jobs")

    distro_rows = []
    result_counts = {}
    total_cells = 0
    unresolved = 0
    for entry in distros:
        if not isinstance(entry, dict):
            continue
        cells = _list_at(entry, "cells")
        devices = _list_at(entry, "devices")
        local = {}
        local_unresolved = 0
        for cell in cells:
            if not isinstance(cell, dict):
                continue
            result = str(cell.get("result") or "unknown")
            local[result] = local.get(result, 0) + 1
            result_counts[result] = result_counts.get(result, 0) + 1
            if cell.get("unresolved_reason"):
                local_unresolved += 1
        total_cells += len(cells)
        unresolved += local_unresolved
        distro_rows.append({
            "distro": entry.get("distro"),
            "source": entry.get("source"),
            "artifact_id": entry.get("artifact_id"),
            "summary_line": entry.get("summary_line"),
            "devices": len(devices),
            "cells": len(cells),
            "unresolved_cells": local_unresolved,
            "results": [[k, local[k]] for k in sorted(local)],
        })

    job_rows = []
    job_status = {}
    durations = []
    suites = 0
    for job in jobs:
        if not isinstance(job, dict):
            continue
        status = str(job.get("status") or "unknown")
        job_status[status] = job_status.get(status, 0) + 1
        if _is_number(job.get("duration_seconds")):
            durations.append(float(job["duration_seconds"]))
        job_suites = _list_at(job, "suites")
        suites += len(job_suites)
        if len(job_rows) < WORKFLOW_JOBS_CAP:
            job_rows.append({
                "job_id": job.get("job_id"),
                "device": job.get("device"),
                "device_type": job.get("device_type"),
                "worker": job.get("worker"),
                "status": status,
                "duration_seconds": job.get("duration_seconds"),
                "candidate_only": bool(job.get("candidate_only")),
                "suites": len(job_suites),
                "error": job.get("error"),
            })

    # Two snapshot shapes exist. A run that completed its matrix work is written
    # with normalised keys (run_id, workflow_file, pr_number). A run abandoned
    # early - PR mapping unresolved, for instance - is written with the raw
    # GitHub run object instead, where the same facts live under other names.
    workflow_file = (workflow.get("workflow_file") or workflow.get("_workflow_file")
                     or str(workflow.get("path") or "").rsplit("/", 1)[-1] or None)
    pr_number = pr.get("pr_number") or workflow.get("pr_number")
    if not pr_number:
        for candidate in _list_at(workflow, "pull_requests"):
            if isinstance(candidate, dict) and candidate.get("number"):
                pr_number = candidate["number"]
                break

    return {
        "run_id": workflow.get("run_id") or workflow.get("id"),
        "file": path.name,
        "workflow_file": workflow_file,
        "conclusion": workflow.get("conclusion"),
        "created_at": workflow.get("created_at"),
        "run_started_at": workflow.get("run_started_at"),
        "title": workflow.get("display_title") or workflow.get("name"),
        "pr_number": pr_number,
        "pr_title": pr.get("pr_title") or workflow.get("display_title"),
        "pr_author": pr.get("pr_author"),
        "pr_url": pr.get("pr_url"),
        "pr_category": pr.get("pr_category"),
        "pr_state": pr.get("state"),
        "base_branch": pr.get("base_branch"),
        "distro_count": len(distro_rows),
        "distros": distro_rows,
        "cell_count": total_cells,
        "unresolved_cells": unresolved,
        "result_counts": [[k, result_counts[k]] for k in sorted(result_counts)],
        "job_count": len(jobs),
        "job_statuses": [[k, job_status[k]] for k in sorted(job_status)],
        "suite_count": suites,
        "job_duration": _percentiles(durations),
        "jobs": job_rows,
        "jobs_truncated": len(jobs) > len(job_rows),
        "export_error": data.get("error") if isinstance(data.get("error"), str) else None,
        "export_errors": [str(e) for e in _list_at(data, "errors")][:50],
    }


# --------------------------------------------------------------------------
# Model assembly
# --------------------------------------------------------------------------

def _build_steps(nodes, warnings):
    """One row per recorded step, in the order they actually ran."""
    prepared = []
    unparsed_times = 0
    for index, entry in enumerate(nodes):
        if not isinstance(entry, dict):
            continue
        # Normalise once, here, so nothing downstream has to cope with a value
        # json.dumps would refuse. A counter that came back as NaN or Infinity -
        # a division by zero inside a timing summary, say - becomes null, and
        # every sum, percentile and chart below stays finite.
        entry = _jsonable_dict(entry)
        started = _parse_ist(entry.get("started_at_ist"))
        finished = _parse_ist(entry.get("finished_at_ist"))
        if started is None and entry.get("started_at_ist"):
            unparsed_times += 1
        prepared.append((started, index, entry, finished))
    if unparsed_times:
        warnings.append("%d step timestamp(s) could not be parsed; those steps keep their "
                        "recorded order." % unparsed_times)

    ordered = sorted(prepared, key=lambda row: (row[0] is None, row[0] if row[0] is not None else 0, row[1]))
    any_epoch = any(row[0] is not None for row in prepared)

    total = 0.0
    for _, _, entry, _ in ordered:
        if _is_number(entry.get("duration_seconds")):
            total += float(entry["duration_seconds"])

    durations_by_name = {}
    for _, _, entry, _ in ordered:
        name = str(entry.get("node", "?"))
        if _is_number(entry.get("duration_seconds")):
            durations_by_name.setdefault(name, []).append(float(entry["duration_seconds"]))
    for values in durations_by_name.values():
        values.sort(reverse=True)

    steps = []
    for position, (started, source_index, entry, finished) in enumerate(ordered):
        name = str(entry.get("node", "?"))
        run_id = entry.get("run_id")
        counts, counts_kind = _coerce_counts(entry.get("counts"))
        extra = {k: v for k, v in entry.items() if k not in KNOWN_NODE_KEYS}
        duration = float(entry["duration_seconds"]) if _is_number(entry.get("duration_seconds")) else 0.0
        peers = durations_by_name.get(name, [])
        rank = peers.index(duration) + 1 if duration in peers else None
        steps.append({
            "i": position + 1,
            "source_index": source_index,
            "node": name,
            "purpose": STEP_PURPOSE.get(name, ""),
            "run_id": run_id,
            "scope": "run" if run_id is None else "workflow",
            "status": str(entry.get("status", "ok")),
            "started_at_ist": entry.get("started_at_ist"),
            "finished_at_ist": entry.get("finished_at_ist"),
            "started_epoch": started,
            "finished_epoch": finished,
            "duration_seconds": round(duration, 3),
            "share_pct": round(duration / total * 100.0, 2) if total > 0 else 0.0,
            "rank": rank,
            "rank_of": len(peers),
            "error": entry.get("error"),
            "counts_kind": counts_kind,
            "headline": _headline(name, counts),
            "metrics": _metric_entries(name, counts),
            "decisions": _decisions(name, str(entry.get("status", "ok")), counts, extra),
            "extra": [{"key": k, "label": EXTRA_LABELS.get(k, k.replace("_", " ")),
                       "kind": _metric_entries(name, {k: v})[0]["kind"],
                       "value": _metric_entries(name, {k: v})[0]["value"]}
                      for k, v in sorted(extra.items())],
            "issues": [],
            "log": [],
            "log_total": 0,
        })
    return steps, round(total, 3), any_epoch


def _step_stats(steps):
    grouped = {}
    for step in steps:
        key = (step["node"], step["scope"])
        bucket = grouped.setdefault(key, {
            "node": step["node"], "scope": step["scope"],
            "purpose": step["purpose"], "count": 0,
            "sum_seconds": 0.0, "statuses": {}, "durations": [],
            "slowest_run_id": None, "slowest_seconds": -1.0,
        })
        bucket["count"] += 1
        bucket["sum_seconds"] += step["duration_seconds"]
        bucket["durations"].append(step["duration_seconds"])
        bucket["statuses"][step["status"]] = bucket["statuses"].get(step["status"], 0) + 1
        if step["duration_seconds"] > bucket["slowest_seconds"]:
            bucket["slowest_seconds"] = step["duration_seconds"]
            bucket["slowest_run_id"] = step["run_id"]

    total = sum(b["sum_seconds"] for b in grouped.values())
    rows = []
    for bucket in grouped.values():
        stats = _percentiles(bucket["durations"])
        rows.append({
            "node": bucket["node"], "scope": bucket["scope"], "purpose": bucket["purpose"],
            "count": bucket["count"],
            "sum_seconds": round(bucket["sum_seconds"], 3),
            "mean_seconds": round(bucket["sum_seconds"] / bucket["count"], 3) if bucket["count"] else 0.0,
            "median_seconds": stats["median_seconds"],
            "p95_seconds": stats["p95_seconds"],
            "max_seconds": stats["max_seconds"],
            "share_pct": round(bucket["sum_seconds"] / total * 100.0, 2) if total > 0 else 0.0,
            "slowest_run_id": bucket["slowest_run_id"],
            "statuses": [[k, bucket["statuses"][k]] for k in sorted(bucket["statuses"])],
        })
    rows.sort(key=lambda row: row["sum_seconds"], reverse=True)
    return rows


def _attach_issues(steps, issues):
    """Attach each recorded issue to the step it belongs to.

    Exact (run_id, node) match where possible. Some issues are recorded against
    the run-wide node name even though a per-workflow step was running, so fall
    back to that run's nearest earlier step and say so.
    """
    exact = {}
    by_run = {}
    for position, step in enumerate(steps):
        exact.setdefault((step["run_id"], step["node"]), []).append(position)
        by_run.setdefault(step["run_id"], []).append(position)

    for index, issue in enumerate(issues):
        run_id = issue.get("run_id")
        run_key = None if run_id in (None, 0) else run_id
        node = issue.get("node")
        issue["index"] = index
        issue["attached_to"] = None
        issue["attached_by"] = None

        candidates = exact.get((run_key, node))
        if candidates:
            position = candidates[0]
            issue["attached_by"] = "exact"
        else:
            position = None
            at = _parse_ist(issue.get("at_ist"))
            for candidate in by_run.get(run_key, []):
                step = steps[candidate]
                if at is None or step["started_epoch"] is None or step["started_epoch"] <= at:
                    position = candidate
            if position is not None:
                issue["attached_by"] = "time"
        if position is not None:
            issue["attached_to"] = steps[position]["i"]
            steps[position]["issues"].append(index)


def _issue_groups(issues):
    groups = {}
    for issue in issues:
        category = str(issue.get("category") or "uncategorised")
        bucket = groups.setdefault(category, {
            "category": category, "count": 0, "patterns": {},
            "rows": [], "truncated": False, "run_ids": set(),
            "pivots": {"test_name": {}, "target": {}, "distro": {}},
        })
        bucket["count"] += 1
        pattern = _reason_pattern(issue.get("reason"))
        bucket["patterns"][pattern] = bucket["patterns"].get(pattern, 0) + 1
        if issue.get("run_id") not in (None, 0):
            bucket["run_ids"].add(issue.get("run_id"))
        for field in ("test_name", "target", "distro"):
            value = issue.get(field)
            if value is not None:
                key = str(value)
                bucket["pivots"][field][key] = bucket["pivots"][field].get(key, 0) + 1
        if len(bucket["rows"]) < ISSUE_ROWS_CAP:
            bucket["rows"].append({
                "index": issue.get("index"),
                "run_id": issue.get("run_id"),
                "workflow_file": issue.get("workflow_file"),
                "node": issue.get("node"),
                "step": issue.get("attached_to"),
                "attached_by": issue.get("attached_by"),
                "at_ist": issue.get("at_ist"),
                "reason": str(issue.get("reason") or "")[:1000],
                "details": {k: _jsonable(v) for k, v in issue.items()
                            if k not in ("run_id", "workflow_file", "category", "node",
                                         "reason", "at_ist", "index", "attached_to",
                                         "attached_by")},
            })
        else:
            bucket["truncated"] = True

    out = []
    for bucket in groups.values():
        patterns = sorted(bucket["patterns"].items(), key=lambda kv: kv[1], reverse=True)
        pivots = {}
        for field, values in bucket["pivots"].items():
            if values:
                pivots[field] = sorted(values.items(), key=lambda kv: kv[1], reverse=True)[:25]
        out.append({
            "category": bucket["category"],
            "count": bucket["count"],
            "affected_runs": len(bucket["run_ids"]),
            "patterns": [{"pattern": p, "count": c} for p, c in patterns[:50]],
            "rows": bucket["rows"],
            "shown": len(bucket["rows"]),
            "truncated": bucket["truncated"],
            "pivots": pivots,
        })
    out.sort(key=lambda row: row["count"], reverse=True)
    return out


def _run_rows(events, steps, issues, summaries):
    """One row per workflow run the pipeline attempted."""
    rows = {}
    globals_ = {}

    def row_for(run_id):
        if run_id not in rows:
            rows[run_id] = {
                "run_id": run_id, "status": "incomplete", "events": [],
                "exported_json": False, "json_file": None, "workflow_file": None,
                "reason": None, "steps": 0, "duration_seconds": 0.0,
                "first_step": None, "last_step": None, "issue_count": 0,
                "statuses": {}, "step_numbers": [],
            }
        return rows[run_id]

    for event in events:
        if not isinstance(event, dict):
            continue
        run_id = event.get("run_id")
        status = str(event.get("status", "?"))
        if run_id in (None, 0):
            bucket = globals_.setdefault(status, {
                "status": status, "count": 0, "first_at_ist": event.get("at_ist"),
                "last_at_ist": event.get("at_ist"), "samples": [],
            })
            bucket["count"] += 1
            bucket["last_at_ist"] = event.get("at_ist")
            if len(bucket["samples"]) < 50:
                bucket["samples"].append({k: _jsonable(v) for k, v in event.items()
                                          if k not in ("status",)})
            continue
        row = row_for(run_id)
        row["events"].append({"status": status, "at_ist": event.get("at_ist"),
                              "details": {k: _jsonable(v) for k, v in event.items()
                                          if k not in ("status", "run_id", "at_ist")}})
        if status == "json_exported":
            row["exported_json"] = True
            row["json_file"] = event.get("json_file") or row["json_file"]
        if status in TERMINAL_EVENTS:
            row["status"] = status
        if event.get("workflow_file"):
            row["workflow_file"] = event.get("workflow_file")
        if event.get("reason"):
            row["reason"] = str(event.get("reason"))

    for step in steps:
        if step["run_id"] in (None, 0):
            continue
        row = row_for(step["run_id"])
        row["steps"] += 1
        row["duration_seconds"] += step["duration_seconds"]
        row["statuses"][step["status"]] = row["statuses"].get(step["status"], 0) + 1
        row["step_numbers"].append(step["i"])
        if row["first_step"] is None:
            row["first_step"] = step["started_at_ist"]
        row["last_step"] = step["finished_at_ist"]

    for issue in issues:
        run_id = issue.get("run_id")
        if run_id in (None, 0):
            continue
        row_for(run_id)["issue_count"] += 1

    for run_id, summary in summaries.items():
        row = row_for(run_id)
        row["workflow_file"] = row["workflow_file"] or summary.get("workflow_file")
        row["pr_number"] = summary.get("pr_number")
        row["pr_title"] = summary.get("pr_title")
        row["pr_author"] = summary.get("pr_author")
        row["pr_url"] = summary.get("pr_url")
        row["json_file"] = row["json_file"] or summary.get("file")
        row["cells"] = summary.get("cell_count")
        row["jobs"] = summary.get("job_count")

    out = []
    for row in rows.values():
        row["duration_seconds"] = round(row["duration_seconds"], 3)
        row["worst_status"] = next((s for s in STATUS_ORDER if s in row["statuses"]), "ok")
        row["statuses"] = [[k, row["statuses"][k]] for k in sorted(row["statuses"])]
        out.append(row)
    out.sort(key=lambda row: (row["first_step"] or "", str(row["run_id"])))
    return out, list(globals_.values())


def _skipped_rows(events, steps):
    """Everything the run decided not to do, with the reason."""
    rows = []
    for event in events:
        if not isinstance(event, dict):
            continue
        status = event.get("status")
        if status == "skipped_in_progress":
            rows.append({
                "kind": "still running",
                "run_id": event.get("run_id"),
                "workflow_file": event.get("workflow_file"),
                "phase": "selection (before fetching)",
                "reason": event.get("reason") or "GitHub has not finished this run",
                "at_ist": event.get("at_ist"),
            })
            continue
        if status != "already_ingested":
            continue
        run_id = event.get("run_id")
        if "skipped_nodes" in event:
            phase = "fast path (selection)"
        elif event.get("workflow_file") and "reason" not in event:
            phase = "pre-filter (before fetching)"
        else:
            phase = "write time (already present)"
        rows.append({
            "kind": "already ingested",
            "run_id": run_id,
            "workflow_file": event.get("workflow_file"),
            "phase": phase,
            "reason": event.get("reason") or "run_id already exists in the destination",
            "at_ist": event.get("at_ist"),
        })

    for step in steps:
        if step["status"] == "skipped_already_ingested":
            rows.append({
                "kind": "write skipped",
                "run_id": step["run_id"],
                "workflow_file": None,
                "phase": "transaction (%s)" % step["node"],
                "reason": "the destination already had this run_id",
                "at_ist": step["started_at_ist"],
                "step": step["i"],
            })
        if step["status"] == "blocked":
            reason = None
            for metric in step["metrics"]:
                if metric["key"] in ("reason", "required_jobs_unavailable"):
                    reason = metric["value"]
            rows.append({
                "kind": "write blocked",
                "run_id": step["run_id"],
                "workflow_file": None,
                "phase": step["node"],
                "reason": json.dumps(_jsonable(reason)) if not isinstance(reason, str) else reason,
                "at_ist": step["started_at_ist"],
                "step": step["i"],
            })
        for entry in step["extra"]:
            if entry["key"] in ("blocked_runs_by_axiom_fk", "retained_jobs") and entry["value"]:
                rows.append({
                    "kind": "retained by cleanup" if entry["key"] == "retained_jobs"
                            else "blocked by references",
                    "run_id": step["run_id"],
                    "workflow_file": None,
                    "phase": step["node"],
                    "reason": "%s: %s" % (entry["label"],
                                          json.dumps(_jsonable(entry["value"]))[:500]),
                    "at_ist": step["started_at_ist"],
                    "step": step["i"],
                })
    return rows


def _timing(steps, step_stats):
    lava = []
    qtlog = []
    slowest = []
    rpc_totals = {}
    for step in steps:
        counts = {m["key"]: m["value"] for m in step["metrics"]}
        if step["node"] == "N5_parallel_LAVA_XMLRPC_enrichment":
            lava.append({
                "run_id": step["run_id"], "step": step["i"],
                "duration_seconds": step["duration_seconds"],
                "requested_jobs": counts.get("requested_jobs"),
                "successful_jobs": counts.get("successful_jobs"),
                "failed_jobs": counts.get("failed_jobs"),
                "median_seconds": counts.get("median_seconds"),
                "p95_seconds": counts.get("p95_seconds"),
                "max_seconds": counts.get("max_seconds"),
            })
        if step["node"] == "N8_fetch_Qt_logs":
            qtlog.append({
                "run_id": step["run_id"], "step": step["i"],
                "duration_seconds": step["duration_seconds"],
                "jobs": counts.get("jobs"),
                "errors": counts.get("errors"),
                "median_seconds": counts.get("median_seconds"),
                "p95_seconds": counts.get("p95_seconds"),
                "max_seconds": counts.get("max_seconds"),
            })
        for metric in step["metrics"]:
            if metric["key"] == "slowest_jobs" and metric["kind"] == "table":
                columns = metric["value"]["columns"]
                for row in metric["value"]["rows"]:
                    record = dict(zip(columns, row))
                    slowest.append({
                        "job_id": record.get("job_id"),
                        "seconds": record.get("seconds"),
                        "run_id": step["run_id"],
                        "step": step["i"],
                        "node": step["node"],
                    })
        for entry in step["extra"]:
            if entry["key"] == "lava_rpc" and entry["kind"] == "map":
                for key, value in entry["value"]:
                    if _is_number(value):
                        rpc_totals[key] = rpc_totals.get(key, 0) + value

    slowest.sort(key=lambda row: row["seconds"] if _is_number(row["seconds"]) else -1,
                 reverse=True)
    requests = rpc_totals.get("multicall_requests", 0) + rpc_totals.get("individual_requests", 0)
    subcalls = rpc_totals.get("multicall_subcalls", 0)
    derived = {}
    if requests:
        derived["subcalls_per_request"] = round(float(subcalls) / requests, 2)
    groups = rpc_totals.get("multicall_requests", 0)
    if groups:
        derived["fallback_rate_pct"] = round(
            rpc_totals.get("multicall_fallback_groups", 0) * 100.0 / groups, 2)
    return {
        "lava": lava,
        "qtlog": qtlog,
        "slowest": slowest[:SLOWEST_JOBS_CAP],
        "slowest_total": len(slowest),
        "rpc_totals": [[k, rpc_totals[k]] for k in sorted(rpc_totals)],
        "rpc_derived": [[k, derived[k]] for k in sorted(derived)],
        "step_share": step_stats,
    }


def _progress(mode, steps):
    """The expected step sequence for this mode, and how far the run got."""
    expected = EXPECTED_STEPS.get(mode or "", [])
    seen = {}
    for step in steps:
        bucket = seen.setdefault(step["node"], {"count": 0, "statuses": {}, "seconds": 0.0})
        bucket["count"] += 1
        bucket["seconds"] += step["duration_seconds"]
        bucket["statuses"][step["status"]] = bucket["statuses"].get(step["status"], 0) + 1

    rows = []
    for name, scope, alternate in expected:
        bucket = seen.pop(name, None)
        if bucket is None:
            status = "not taken" if alternate else "not reached"
        else:
            status = next((s for s in STATUS_ORDER if s in bucket["statuses"]), "ok")
        rows.append({
            "node": name,
            "purpose": STEP_PURPOSE.get(name, ""),
            "scope": scope,
            "alternate": alternate,
            "count": bucket["count"] if bucket else 0,
            "seconds": round(bucket["seconds"], 3) if bucket else 0.0,
            "status": status,
            "statuses": [[k, bucket["statuses"][k]] for k in sorted(bucket["statuses"])] if bucket else [],
        })
    # Steps that ran but are not in the expected list for this mode still belong
    # in the strip, otherwise the report would quietly hide them.
    for name, bucket in seen.items():
        rows.append({
            "node": name, "purpose": STEP_PURPOSE.get(name, ""),
            "scope": "run", "alternate": False, "count": bucket["count"],
            "seconds": round(bucket["seconds"], 3),
            "status": next((s for s in STATUS_ORDER if s in bucket["statuses"]), "ok"),
            "statuses": [[k, bucket["statuses"][k]] for k in sorted(bucket["statuses"])],
            "unexpected": True,
        })
    return rows


def _outcome(meta, steps, run_rows):
    if meta.get("interrupted"):
        return {"status": "interrupted", "label": "Interrupted",
                "detail": "The run was stopped before it finished."}
    if meta.get("error"):
        return {"status": "error", "label": "Failed",
                "detail": str(meta.get("error"))}
    failed = sum(1 for row in run_rows if row["status"] == "failed")
    incomplete = sum(1 for row in run_rows if row["status"] == "incomplete")
    errors = sum(1 for step in steps if step["status"] == "error")
    if failed or incomplete:
        return {"status": "partial", "label": "Completed with failures",
                "detail": "%d workflow run(s) failed, %d never reached a terminal state."
                          % (failed, incomplete)}
    if errors:
        return {"status": "partial", "label": "Completed with step errors",
                "detail": "%d step(s) reported an error." % errors}
    if meta.get("cleanup_preview") or meta.get("cleanup"):
        return {"status": "ok", "label": "Cleanup reported", "detail": None}
    return {"status": "ok", "label": "Completed", "detail": None}


def _wall_clock(steps, log_records, instrumented, created_at=None):
    """The widest span the run is known to cover, and what sits outside steps.

    Step timestamps alone understate the run. Time spent before the first step,
    and the gap between the last step and the moment the run actually stopped,
    belong to no step at all - and on an interrupted run that gap is usually the
    most interesting number on the page. So bound the run by everything known:
    when the output directory was created, every step edge, and every log line.
    """
    first, last = {}, {}

    def consider(label, epoch):
        if epoch is None:
            return
        if not first or epoch < first["epoch"]:
            first.update({"label": label, "epoch": epoch})
        if not last or epoch > last["epoch"]:
            last.update({"label": label, "epoch": epoch})

    consider("directory created", _parse_ist(created_at) if created_at else None)
    for step in steps:
        consider("first step", step["started_epoch"])
        consider("last step", step["finished_epoch"])
    for record in log_records:
        if record.get("ts"):
            consider("log line", _parse_ist(record["ts"]))

    if first and last and last["epoch"] > first["epoch"]:
        wall = last["epoch"] - first["epoch"]
        source = "%s to %s" % (first["label"], last["label"])
    else:
        wall = instrumented
        source = "sum of steps (no usable timestamps)"
    return {
        "wall_seconds": round(wall, 3),
        "wall_source": source,
        "instrumented_seconds": round(instrumented, 3),
        "outside_steps_seconds": round(max(0.0, wall - instrumented), 3),
        "first_step_at": min((s["started_at_ist"] for s in steps
                              if s.get("started_at_ist")), default=None),
        "last_step_at": max((s["finished_at_ist"] for s in steps
                             if s.get("finished_at_ist")), default=None),
    }


def build_report_model(run_dir, manifest=None):
    """Assemble everything the page needs. Degrades rather than raising."""
    run_dir = Path(run_dir)
    warnings = []

    source = manifest if isinstance(manifest, dict) else _read_manifest(run_dir, warnings)
    nodes = _list_at(source, "nodes")
    events = [_jsonable_dict(row) for row in _list_at(source, "runs")
              if isinstance(row, dict)]
    if source.get("nodes") is not None and not isinstance(source.get("nodes"), list):
        warnings.append('manifest "nodes" is not a list; no steps could be read.')
    if source.get("runs") is not None and not isinstance(source.get("runs"), list):
        warnings.append('manifest "runs" is not a list; no run events could be read.')
    json_files = _list_at(source, "json_files")
    meta = {k: _jsonable(v) for k, v in source.items()
            if k not in ("nodes", "runs", "json_files")}
    mode = str(meta.get("mode") or "")

    steps, instrumented, has_epochs = _build_steps(nodes, warnings)
    issues, issues_present = _read_issues(run_dir, warnings)
    _attach_issues(steps, issues)

    log_records, log_total = _parse_log(run_dir, warnings)
    spans = _log_spans(log_records)
    consumed = {}
    for step in steps:
        key = (step["node"], "-" if step["run_id"] is None else str(step["run_id"]))
        available = spans.get(key, [])
        position = consumed.get(key, 0)
        if position < len(available):
            start, end = available[position]
            consumed[key] = position + 1
            inner = list(range(start, end + 1))
            step["log_total"] = len(inner)
            step["log"] = inner[:STEP_LOG_LINES_CAP]

    summaries = {}
    files_read = 0
    for name in sorted(set(json_files)) or []:
        if files_read >= WORKFLOW_FILE_CAP:
            break
        path = run_dir / str(name)
        if not path.is_file():
            continue
        summary = _workflow_file_summary(path, warnings)
        files_read += 1
        if summary and summary.get("run_id") is not None:
            summaries[summary["run_id"]] = summary
    if not json_files:
        for path in sorted(run_dir.glob("workflow_*.json"))[:WORKFLOW_FILE_CAP]:
            summary = _workflow_file_summary(path, warnings)
            files_read += 1
            if summary and summary.get("run_id") is not None:
                summaries[summary["run_id"]] = summary

    run_rows, global_events = _run_rows(events, steps, issues, summaries)
    stats = _step_stats(steps)
    issue_groups = _issue_groups(issues)
    skipped = _skipped_rows(events, steps)
    timing = _timing(steps, stats)
    progress = _progress(mode, steps)
    clock = _wall_clock(steps, log_records, instrumented, meta.get("created_at_ist"))

    # Only json and ingest record a "selected" total, and only when they reach
    # the end. An interrupted run has none, so recover it from the selection
    # step - and say so, because that figure then counts work never started.
    selected = meta.get("selected")
    if not _is_number(selected):
        for step in steps:
            if step["node"] in ("N1_select_workflows", "N0_cleanup_preflight",
                                "N2_select_unlogged_jobs"):
                for metric in step["metrics"]:
                    if metric["key"] in ("selected_runs", "selected_workflows", "runs_selected"):
                        if _is_number(metric["value"]):
                            selected = metric["value"]
        if _is_number(selected) and (meta.get("interrupted") or meta.get("error")):
            warnings.append("The run did not finish normally, so the manifest has no "
                            "\"selected\" total; the figure shown is the one the selection "
                            "step reported and includes work never started.")

    status_counts = {}
    for step in steps:
        status_counts[step["status"]] = status_counts.get(step["status"], 0) + 1
    run_status_counts = {}
    for row in run_rows:
        run_status_counts[row["status"]] = run_status_counts.get(row["status"], 0) + 1

    kpis = {
        "selected": selected,
        "processed": meta.get("processed"),
        "failed": meta.get("failed"),
        "workflows_tracked": len(run_rows),
        "steps": len(steps),
        "step_statuses": [[k, status_counts[k]] for k in sorted(status_counts)],
        "run_statuses": [[k, run_status_counts[k]] for k in sorted(run_status_counts)],
        "issues": len(issues),
        "issue_categories": len(issue_groups),
        "json_files": len(json_files) or files_read,
        "log_lines": log_total,
    }

    # Cap the raw log last, so step slices still point at real indexes.
    log_view = log_records
    log_capped = False
    if log_total > LOG_RECORD_CAP:
        tail = LOG_RECORD_CAP - LOG_HEAD_KEEP
        omitted = log_total - LOG_RECORD_CAP
        log_view = (
            [dict(record, i=i) for i, record in enumerate(log_records[:LOG_HEAD_KEEP])]
            + [{"ts": "", "level": "META", "i": -1,
                "msg": "... %d line(s) omitted from this view; execution.log has all %d ..."
                       % (omitted, log_total)}]
            + [dict(record, i=log_total - tail + i)
               for i, record in enumerate(log_records[-tail:])]
        )
        log_capped = True
    else:
        log_view = [dict(record, i=i) for i, record in enumerate(log_records)]

    limits = [
        {"name": "Issue rows per category", "limit": ISSUE_ROWS_CAP,
         "hit": any(g["truncated"] for g in issue_groups),
         "note": "full list in failed_corrupted_workflows.jsonl"},
        {"name": "Log lines shown per step", "limit": STEP_LOG_LINES_CAP,
         "hit": any(s["log_total"] > STEP_LOG_LINES_CAP for s in steps),
         "note": "full text in execution.log"},
        {"name": "Log lines in the Log tab", "limit": LOG_RECORD_CAP,
         "hit": log_capped, "note": "full text in execution.log"},
        {"name": "LAVA job rows per workflow", "limit": WORKFLOW_JOBS_CAP,
         "hit": any(s.get("jobs_truncated") for s in summaries.values()),
         "note": "full list in workflow_<id>.json"},
        {"name": "workflow_<id>.json files summarised", "limit": WORKFLOW_FILE_CAP,
         "hit": files_read >= WORKFLOW_FILE_CAP, "note": "files beyond this are not summarised"},
        {"name": "Slowest job rows", "limit": SLOWEST_JOBS_CAP,
         "hit": timing["slowest_total"] > SLOWEST_JOBS_CAP, "note": "per-step lists are complete"},
        {"name": "Timeline lanes", "limit": GANTT_LANE_CAP,
         "hit": len(run_rows) > GANTT_LANE_CAP, "note": "all workflows appear in other tabs"},
    ]
    for limit in limits:
        if limit["hit"]:
            warnings.append("Display limit reached: %s (%d) - %s."
                            % (limit["name"], limit["limit"], limit["note"]))

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_ist": datetime.now(IST).isoformat(),
        "run_dir": run_dir.name,
        "run_dir_full": str(run_dir),
        "meta": meta,
        "mode": mode,
        "outcome": _outcome(meta, steps, run_rows),
        "kpis": kpis,
        "clock": clock,
        "progress": progress,
        "steps": steps,
        "step_stats": stats,
        "workflows": run_rows,
        "workflow_details": [summaries[k] for k in sorted(summaries, key=str)],
        "global_events": global_events,
        "issues": {
            "file_present": issues_present,
            "total": len(issues),
            "groups": issue_groups,
        },
        "skipped": skipped,
        "timing": timing,
        "logs": {"records": log_view, "total": log_total, "capped": log_capped,
                 "ordering": "timestamp" if has_epochs else "recorded order"},
        "limits": limits,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def render_report(run_dir, manifest=None):
    """Write run_dir/report.html and return its path."""
    from . import report_html

    run_dir = Path(run_dir)
    try:
        model = build_report_model(run_dir, manifest=manifest)
    except Exception as exc:
        model = {
            "schema_version": SCHEMA_VERSION,
            "generated_at_ist": datetime.now(IST).isoformat(),
            "run_dir": run_dir.name, "run_dir_full": str(run_dir),
            "meta": {}, "mode": "", "kpis": {},
            "outcome": {"status": "error", "label": "Report incomplete",
                        "detail": "%s: %s" % (type(exc).__name__, exc)},
            "clock": {}, "progress": [], "steps": [], "step_stats": [],
            "workflows": [], "workflow_details": [], "global_events": [],
            "issues": {"file_present": False, "total": 0, "groups": []},
            "skipped": [], "timing": {}, "logs": {"records": [], "total": 0},
            "limits": [],
            "warnings": ["The report model could not be built: %s: %s"
                         % (type(exc).__name__, exc)],
        }
    path = run_dir / "report.html"
    path.write_text(report_html.render_html(model), encoding="utf-8")
    return path


def resolve_run_dir(value):
    """Accept a run directory, a manifest.json path, or a parent of run dirs."""
    if value is None:
        raise ValueError("--manifest is required in report mode")
    path = Path(value)
    if path.is_file():
        if path.name == "manifest.json":
            return path.parent
        raise ValueError("%s is not a run directory or a manifest.json" % path)
    if not path.is_dir():
        raise ValueError("%s does not exist" % path)
    return path


def render_report_tree(path):
    """Render one run directory, or every run directory directly beneath it."""
    path = Path(path)
    if (path / "manifest.json").is_file():
        return [render_report(path)]
    written = []
    for child in sorted(p for p in path.iterdir() if p.is_dir()):
        if (child / "manifest.json").is_file():
            written.append(render_report(child))
    if not written:
        raise ValueError("no manifest.json found in %s or any directory directly beneath it"
                         % path)
    return written
