from __future__ import annotations

import json
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from statistics import median
from time import perf_counter

from .config import Settings, ist_day
from .github import GitHubClient, IncompleteRunError, make_pr_record, make_run_record
from .lava import LavaClient
from .models import Cell, DistroData, JobData, WorkflowData
from .parsing import plain
from .qtlogs import build_log_rows, error_log_payload, needs_raw_log
from .runlog import RunOutput
from .storage import AlreadyIngested, Store
from .synctrack import SyncTracker, tracker_for

# Nodes a single workflow runs on the happy path, used only to scale
# progress_pct. Over-running it is harmless: the percentage is capped below 100
# until the run actually finishes.
NODES_PER_RUN = 8


def _is_finished(run: dict) -> bool:
    """Whether GitHub is done with this run.

    A queued or in-progress run has no result to store: its matrix is partly
    filled, its summary artifact may not be published yet, and
    `workflow_run.conclusion` would be NULL. Because ingestion is insert-only
    and run-id guarded, storing it now would freeze that half state forever --
    a later pass would see the run id and skip it. Leaving it unselected is
    what lets the next pass over the same window pick it up complete.
    """
    status = str(run.get("status") or "").casefold()
    conclusion = str(run.get("conclusion") or "").casefold()
    # conclusion is the authoritative signal -- it is NULL for everything
    # GitHub has not finished, and set for cancelled and failed runs, which are
    # finished and still worth storing. status is checked too, and an absent
    # status is accepted because a stored snapshot may not carry the field.
    return status in {"completed", ""} and bool(conclusion)


def execute(args, settings: Settings, output: RunOutput) -> int:
    if args.mode == "cleanup":
        return _cleanup(args, settings, output)
    if args.mode == "logs-only":
        return _logs_only(args, settings, output)
    if args.mode in {"json", "ingest"}:
        return _ingest(args, settings, output)
    raise ValueError(f"Unsupported mode {args.mode}")


def _ingest(args, settings: Settings, output: RunOutput) -> int:
    """Open the tracking row, run the ingest, and close the row on every path.

    The tracking row is opened before the first unit of work and closed in a
    finally, so a crashed run leaves an `error` row rather than one stuck at
    `running` forever.
    """
    store = None
    if args.mode == "ingest":
        store = Store(args.backend, settings)
        with output.node("N0_destination_schema_preflight") as node:
            node["counts"] = store.ensure_schema(
                allow_migration=getattr(args, "allow_schema_migration", False))
    tracker = tracker_for(store, getattr(args, "sync_tracking", None), output.logger)
    output.tracker = tracker
    counters: dict = {"runs_synced": 0, "prs_synced": 0, "tables_synced": 0, "jobs_triaged": 0}
    tracker.start(args.start_date, args.end_date)
    try:
        code = _ingest_runs(args, settings, output, store, tracker, counters)
    except BaseException as exc:
        tracker.finish("error", counters, "{}: {}".format(type(exc).__name__, exc))
        raise
    failed = int(counters.pop("_failed", 0))
    unmapped = int(counters.pop("_unmapped", 0))
    tracker.finish(*_outcome(counters, failed, unmapped))
    return code


def _outcome(counters: dict, failed: int, unmapped: int) -> tuple:
    """Turn the run tally into (status, counters, error_msg, detail) for tracking.

    A sync that ingested what it could is a successful sync, even though some
    runs in the window were unusable; only a sync that hit failures and ingested
    nothing is an error. Without that distinction every tracking row would read
    `error`, because most of a normal day's selected runs have no PR
    association. The per-run detail lives in report.html and
    failed_corrupted_workflows.jsonl either way.
    """
    synced = int(counters.get("runs_synced", 0) or 0)
    notes = []
    if unmapped:
        notes.append("{} run(s) skipped: no PR association".format(unmapped))
    other = max(0, failed - unmapped)
    if other:
        notes.append("{} workflow(s) failed; see failed_corrupted_workflows.jsonl".format(other))
    ok = synced > 0 or not failed
    summary = "Sync complete - {} runs, {} PRs, {} distro tables".format(
        synced, counters.get("prs_synced", 0), counters.get("tables_synced", 0))
    if notes:
        summary = "{} ({})".format(summary, "; ".join(notes))
    if ok:
        # error_msg stays empty on a successful sync: the dashboard renders it
        # as a failure reason, and these notes are not one.
        return ("ok", counters, None, summary)
    return ("error", counters, "; ".join(notes) or "Sync failed with nothing ingested", None)


def _ingest_runs(args, settings: Settings, output: RunOutput, store: Store | None,
                 tracker: SyncTracker, counters: dict) -> int:
    if args.mode == "ingest" and args.workflow_id is not None and store.has_run(args.workflow_id):
        with output.node("N1_select_workflows") as node:
            output.event("already_ingested", args.workflow_id, backend=args.backend,
                         skipped_nodes=["GitHub details", "artifacts", "LAVA", "DB writes"])
            node["counts"] = {"selected_runs": 0, "already_ingested": 1}
        output.finish(mode=args.mode, backend=args.backend, selected=0,
                      skipped_already_ingested=1)
        return 0

    settings.require_github()
    github = GitHubClient(settings)
    skipped_existing = 0
    skipped_running = 0
    with output.node("N1_select_workflows") as node:
        if args.workflow_id is not None:
            runs = [github.run_by_id(args.workflow_id)]
            runs[0]["_workflow_file"] = _workflow_file(runs[0])
        else:
            runs = github.workflow_runs(args.start_date, args.end_date)
        # Unfinished runs are dropped in every mode, so --mode json stays an
        # honest preview of what an ingest of the same window would select.
        pending = []
        for run in runs:
            if _is_finished(run):
                pending.append(run)
                continue
            skipped_running += 1
            output.event("skipped_in_progress", int(run["id"]),
                         workflow_file=run.get("_workflow_file"),
                         run_status=run.get("status"), conclusion=run.get("conclusion"),
                         reason="GitHub has not finished this run; a later pass will pick it up")
        runs = pending
        if store and args.workflow_id is None:
            pending = []
            for run in runs:
                if store.has_run(int(run["id"])):
                    skipped_existing += 1
                    output.event("already_ingested", int(run["id"]), backend=args.backend,
                                 workflow_file=run.get("_workflow_file"),
                                 skipped_nodes=["PR lookup", "artifacts", "LAVA", "DB writes"])
                else:
                    pending.append(run)
            runs = pending
        node["counts"] = {"selected_runs": len(runs), "already_ingested": skipped_existing,
                          "in_progress": skipped_running}
    tracker.total(3 + NODES_PER_RUN * len(runs))

    if not runs:
        output.finish(mode=args.mode, backend=getattr(args, "backend", None), selected=0,
                      skipped_already_ingested=skipped_existing,
                      skipped_in_progress=skipped_running)
        return 0

    start_date = args.start_date or min(_run_day(run) for run in runs)
    end_date = args.end_date or max(_run_day(run) for run in runs)
    tracker.dates(start_date, end_date)
    with output.node("N2_resolve_PR_associations") as node:
        pr_by_run = github.resolve_prs(runs, start_date, end_date)
        node["counts"] = {"mapped": len(pr_by_run), "unmapped": len(runs) - len(pr_by_run)}
    counters["prs_synced"] = len(pr_by_run)

    processed = 0
    failed = 0
    # Counted apart from `failed` for run tracking only. On a normal day most
    # selected runs carry no PR association at all, and a run without one holds
    # nothing this schema can store; calling that a failed sync would mark every
    # tracking row `error`. The per-run records in report.html and
    # failed_corrupted_workflows.jsonl are unchanged.
    unmapped = 0
    for raw_run in runs:
        run_id = int(raw_run["id"])
        workflow_file = raw_run.get("_workflow_file") or _workflow_file(raw_run)
        raw_run["_workflow_file"] = workflow_file
        pr = pr_by_run.get(run_id)
        run_trace: list[dict] = []
        with _node(output, run_trace, "N2_map_PR_to_workflow", run_id) as node:
            node["status"] = "ok" if pr else "error"
            node["counts"] = {"mapped": bool(pr)}
            if not pr:
                node["error"] = "No explicit Actions-bot run URL could be associated with a PR"
        if not pr:
            failed += 1
            unmapped += 1
            output.failure(run_id, workflow_file, "pr_unmapped", "N2_resolve_PR_associations",
                           "No explicit Actions-bot run URL could be associated with a PR")
            output.event("failed", run_id, reason="pr_unmapped")
            if args.mode == "json" or args.export_json:
                output.write_workflow_json(run_id, {
                    "workflow": _safe_run(raw_run), "pull_request": None,
                    "error": "PR mapping unresolved", "nodes": run_trace,
                    "qt_logs": {"status": "deferred", "raw_log_text": "<not fetched in JSON mode>"},
                })
            continue

        summary_error = None
        try:
            with _node(output, run_trace, "N3_fetch_distro_summaries", run_id) as node:
                parsed_tables = github.summaries_for_run(raw_run, settings)
                node["counts"] = {"distros": len(parsed_tables),
                                  "cells": sum(len(t["cells"]) for t in parsed_tables),
                                  "sources": _count_by(parsed_tables, "source")}
        except IncompleteRunError as exc:
            failed += 1
            summary_error = str(exc)
            output.failure(run_id, workflow_file, "incomplete_distro_data", "N3_fetch_distro_summaries",
                           str(exc), reasons=exc.reasons,
                           recovered_distros=len(exc.partial_tables))
            output.event("partial_data" if exc.partial_tables else "failed", run_id,
                         reason="incomplete_distro_data", details=exc.reasons,
                         recovered_distros=len(exc.partial_tables))
            parsed_tables = exc.partial_tables
            if not parsed_tables or (args.mode != "json" and not args.export_json):
                if args.mode == "json" or args.export_json:
                    output.write_workflow_json(run_id, {
                        "workflow": _safe_run(raw_run), "pull_request": make_pr_record(pr),
                        "error": str(exc),
                        "distros": [], "lava_jobs": [],
                        "errors": [{"node": "N3_fetch_distro_summaries", "reasons": exc.reasons}],
                        "nodes": run_trace,
                        "qt_logs": {"status": "deferred", "raw_log_text": "<not fetched in JSON mode>"},
                    })
                continue
            if run_trace:
                run_trace[-1]["status"] = "partial"
                run_trace[-1]["counts"] = {
                    "distros": len(parsed_tables),
                    "cells": sum(len(t["cells"]) for t in parsed_tables),
                    "sources": _count_by(parsed_tables, "source"),
                    "missing_data_reasons": exc.reasons,
                }
        except Exception as exc:
            failed += 1
            output.failure(run_id, workflow_file, "github_fetch_error", "N3_fetch_distro_summaries", str(exc))
            output.event("failed", run_id, reason="github_fetch_error", detail=str(exc))
            if args.mode == "json" or args.export_json:
                output.write_workflow_json(run_id, {
                    "workflow": _safe_run(raw_run), "pull_request": make_pr_record(pr),
                    "error": str(exc), "nodes": run_trace,
                    "qt_logs": {"status": "deferred", "raw_log_text": "<not fetched in JSON mode>"},
                })
            continue

        distros = [DistroData(**table) for table in parsed_tables]
        with _node(output, run_trace, "N4_build_unique_LAVA_job_worklist", run_id) as node:
            direct_ids = {cell.lava_job_id for d in distros for cell in d.cells if cell.lava_job_id}
            candidate_ids = {jid for d in distros for cell in d.cells if not cell.lava_job_id
                             for jid in cell.candidate_job_ids}
            job_ids = sorted(direct_ids | candidate_ids)
            node["counts"] = {"unique_jobs": len(job_ids), "direct_jobs": len(direct_ids),
                              "candidate_jobs": len(candidate_ids - direct_ids)}

        jobs: dict[int, JobData] = {}
        job_fetch_seconds: dict[int, float] = {}
        lava_rpc_metrics = {}
        with _node(output, run_trace, "N5_parallel_LAVA_XMLRPC_enrichment", run_id) as node:
            if job_ids:
                try:
                    lava = LavaClient(settings)
                except Exception as exc:
                    lava = None
                    output.failure(run_id, workflow_file, "lava_credentials_missing", "N5_parallel_LAVA_XMLRPC_enrichment", str(exc))
                if lava:
                    with ThreadPoolExecutor(max_workers=settings.lava_workers) as pool:
                        futures = {
                            pool.submit(_fetch_job_timed, lava, jid): jid
                            for jid in job_ids
                        }
                        for future in as_completed(futures):
                            jid = futures[future]
                            try:
                                job, error, elapsed = future.result()
                                job_fetch_seconds[jid] = elapsed
                                if error:
                                    raise error
                                jobs[jid] = job
                            except Exception as exc:
                                jobs[jid] = JobData(job_id=jid, error=str(exc), candidate_only=jid not in direct_ids)
                                output.failure(run_id, workflow_file, "lava_job_api_error",
                                               "N5_parallel_LAVA_XMLRPC_enrichment", str(exc), job_id=jid)
                    lava_rpc_metrics = lava.metrics_snapshot()
                else:
                    for jid in job_ids:
                        jobs[jid] = JobData(job_id=jid, error="LAVA credentials missing", candidate_only=jid not in direct_ids)
            node["counts"] = {"requested_jobs": len(job_ids),
                              "successful_jobs": sum(not j.error for j in jobs.values()),
                              "failed_jobs": sum(bool(j.error) for j in jobs.values()),
                              "workers": settings.lava_workers,
                              **_duration_summary(job_fetch_seconds)}
            node["lava_rpc"] = lava_rpc_metrics

        with _node(output, run_trace, "N6_resolve_matrix_cell_identifiers", run_id) as node:
            resolved = _resolve_cells(distros, jobs)
            used_jobs = resolved["used_job_ids"]
            for jid, job in jobs.items():
                job.candidate_only = jid not in used_jobs
            node["counts"] = {"cells": resolved["cells"], "resolved_testcases": resolved["resolved"],
                              "unresolved_cells": resolved["unresolved"], "jobs_used": len(used_jobs)}
            for unresolved in resolved["unresolved_details"]:
                failure_details = {k: v for k, v in unresolved.items() if k != "reason"}
                output.failure(run_id, workflow_file, "unresolved_LAVA_cell", "N6_resolve_matrix_cell_identifiers",
                               unresolved["reason"], **failure_details)

        data = WorkflowData(
            run=make_run_record(raw_run, int(pr["number"])),
            pr=make_pr_record(pr), distros=distros, jobs=jobs,
            errors=([{"node": "N3_fetch_distro_summaries", "error": summary_error}]
                    if summary_error else []) +
                   [{"job_id": jid, "error": job.error}
                    for jid, job in jobs.items() if job.error],
            node_results=run_trace,
        )

        json_filename = None
        export_json = args.mode == "json" or args.export_json
        with _node(output, run_trace, "N7_export_JSON_if_requested", run_id) as node:
            if export_json:
                # The export is written before any database transaction starts.
                json_filename = output.write_workflow_json(run_id, data.json())
                node["counts"] = {"exported": True, "json_file": json_filename,
                                  "qt_logs": "deferred", "qt_log_jobs_deferred": len(used_jobs)}
            else:
                node["counts"] = {"exported": False}
        if json_filename:
            data.node_results = run_trace
            output.write_workflow_json(run_id, data.json())
            output.event("json_exported", run_id, file=json_filename,
                         cells=resolved["cells"], jobs=len(used_jobs))
        if args.mode == "json":
            processed += 1
            continue

        if summary_error:
            with _node(output, run_trace, "N8_block_write_for_incomplete_workflow", run_id) as node:
                node["status"] = "blocked"
                node["counts"] = {"database_write": False, "reason": "incomplete_distro_data"}
            output.event("failed", run_id, reason="incomplete_distro_data",
                         database_write=False, recovered_distros=len(distros))
            if json_filename:
                data.node_results = run_trace
                output.write_workflow_json(run_id, data.json())
            continue

        unavailable_jobs = [jid for jid in sorted(used_jobs)
                            if jid not in jobs or jobs[jid].error]
        if unavailable_jobs:
            with _node(output, run_trace, "N8_block_write_for_missing_LAVA_job_data", run_id) as node:
                node["status"] = "blocked"
                node["counts"] = {"required_jobs_unavailable": unavailable_jobs}
            failed += 1
            output.failure(
                run_id, workflow_file, "required_lava_job_data_unavailable",
                "N8_block_write_for_missing_LAVA_job_data",
                "Required LAVA job details/suite data could not be fetched; destination transaction was not started.",
                job_ids=unavailable_jobs,
            )
            output.event("failed", run_id, reason="required_lava_job_data_unavailable",
                         job_ids=unavailable_jobs)
            if json_filename:
                data.node_results = run_trace
                output.write_workflow_json(run_id, data.json())
            continue

        qt_payloads = {}
        log_fetch_seconds: dict[int, float] = {}
        logs_skipped_boot_only = 0
        with _node(output, run_trace, "N8_fetch_Qt_logs", run_id) as node:
            if used_jobs:
                lava = LavaClient(settings)
                names_by_job: dict[int, set[str]] = {}
                for distro in distros:
                    for cell in distro.cells:
                        if cell.lava_job_id in used_jobs:
                            names_by_job.setdefault(cell.lava_job_id, set()).add(cell.test_name)
                with ThreadPoolExecutor(max_workers=settings.lava_log_workers) as pool:
                    futures = {}
                    for jid in sorted(used_jobs):
                        job = jobs.get(jid)
                        if not job or job.error:
                            qt_payloads[jid] = error_log_payload(job.status if job else None,
                                                                 job.error if job else "LAVA metadata unavailable")
                            log_fetch_seconds[jid] = 0.0
                            continue
                        testcases = sorted(names_by_job.get(jid, set()))
                        if not needs_raw_log(job.status, testcases):
                            # build_log_rows ignores the body for these, so the
                            # download would be fetched only to be discarded.
                            qt_payloads[jid] = build_log_rows(jid, job, testcases, "")
                            log_fetch_seconds[jid] = 0.0
                            if job.status == "complete":
                                logs_skipped_boot_only += 1
                            continue
                        futures[pool.submit(_fetch_and_build_qt_timed, lava, jid, job, testcases)] = jid
                    for future in as_completed(futures):
                        jid = futures[future]
                        try:
                            payload, error, elapsed = future.result()
                            log_fetch_seconds[jid] = elapsed
                            if error:
                                raise error
                            qt_payloads[jid] = payload
                        except Exception as exc:
                            log_fetch_seconds.setdefault(jid, 0.0)
                            qt_payloads[jid] = error_log_payload(jobs[jid].status, exc)
                            output.failure(run_id, workflow_file, "qt_log_fetch_error", "N8_fetch_Qt_logs",
                                           str(exc), job_id=jid)
            node["counts"] = {"jobs": len(qt_payloads),
                              "errors": sum(p.get("fetch_status") == "error" for p in qt_payloads.values()),
                              "logs_skipped_boot_only": logs_skipped_boot_only,
                              "workers": settings.lava_log_workers,
                              **_duration_summary(log_fetch_seconds)}

        already_ingested = False
        try:
            with _node(output, run_trace, "N9_write_workflow_transaction", run_id) as node:
                try:
                    store.persist_workflow(data, qt_payloads)
                except AlreadyIngested:
                    already_ingested = True
                    node["status"] = "skipped_already_ingested"
                    node["counts"] = {"backend": args.backend}
                else:
                    node["counts"] = {"backend": args.backend, "distros": len(distros),
                                      "cells": resolved["cells"], "jobs": len(used_jobs),
                                      "qt_log_jobs": len(qt_payloads)}
        except AlreadyIngested:
            # Defensive: Store currently raises this inside the block above.
            already_ingested = True
        except Exception as exc:
            failed += 1
            output.failure(run_id, workflow_file, "database_write_error",
                           "N9_write_workflow_transaction", str(exc))
            output.event("failed", run_id, reason="database_write_error", detail=str(exc))
            if json_filename:
                data.node_results = run_trace
                output.write_workflow_json(run_id, data.json())
            continue
        if already_ingested:
            output.event("already_ingested", run_id, backend=args.backend,
                         reason="concurrent insert won run_id guard")
            if json_filename:
                data.node_results = run_trace
                output.write_workflow_json(run_id, data.json())
            continue
        if json_filename:
            data.node_results = run_trace
            output.write_workflow_json(run_id, data.json())
        processed += 1
        counters["runs_synced"] = processed
        if args.mode == "ingest":
            counters["tables_synced"] += len(distros)
        output.event("ingested", run_id, backend=args.backend,
                     distros=len(distros), cells=resolved["cells"], jobs=len(used_jobs))

    counters["_failed"] = failed
    counters["_unmapped"] = unmapped
    output.finish(mode=args.mode, backend=getattr(args, "backend", None),
                  selected=len(runs), processed=processed, failed=failed,
                  skipped_already_ingested=skipped_existing,
                  skipped_in_progress=skipped_running,
                  lava_workers=settings.lava_workers,
                  lava_log_workers=settings.lava_log_workers)
    return 1 if failed else 0


def _fetch_and_build_qt(lava: LavaClient, job_id: int, job: JobData, testcases: list[str]) -> dict:
    text = lava.fetch_log(job_id)
    return build_log_rows(job_id, job, testcases, text)


def _fetch_job_timed(lava: LavaClient, job_id: int) -> tuple[JobData | None, Exception | None, float]:
    started = perf_counter()
    try:
        return lava.fetch_job(job_id), None, perf_counter() - started
    except Exception as exc:
        return None, exc, perf_counter() - started


def _fetch_and_build_qt_timed(
    lava: LavaClient, job_id: int, job: JobData, testcases: list[str],
) -> tuple[dict | None, Exception | None, float]:
    started = perf_counter()
    try:
        return _fetch_and_build_qt(lava, job_id, job, testcases), None, perf_counter() - started
    except Exception as exc:
        return None, exc, perf_counter() - started


def _duration_summary(durations: dict[int, float]) -> dict:
    if not durations:
        return {"timing_jobs": 0}
    ordered = sorted(durations.items(), key=lambda row: row[1])
    seconds = [elapsed for _, elapsed in ordered]
    p95_index = max(0, math.ceil(len(seconds) * 0.95) - 1)
    return {
        "timing_jobs": len(seconds),
        "median_seconds": round(median(seconds), 3),
        "p95_seconds": round(seconds[p95_index], 3),
        "max_seconds": round(seconds[-1], 3),
        "slowest_jobs": [
            {"job_id": job_id, "seconds": round(elapsed, 3)}
            for job_id, elapsed in reversed(ordered[-5:])
        ],
    }


def _resolve_cells(distros: list[DistroData], jobs: dict[int, JobData]) -> dict:
    used: set[int] = set()
    for distro in distros:
        for cell in distro.cells:
            if cell.lava_job_id:
                used.add(cell.lava_job_id)
    resolved_count = unresolved_count = 0
    details = []
    for distro in distros:
        for cell in distro.cells:
            candidates = set(cell.candidate_job_ids)
            if cell.lava_job_id:
                candidates.add(cell.lava_job_id)
            missing_eligible_link = cell.result not in {"na", "skip"} and not cell.lava_url
            if not candidates and not cell.lava_test_id and not missing_eligible_link:
                continue
            matches = []
            for jid in sorted(candidates):
                bundle = jobs.get(jid)
                if not bundle or bundle.error:
                    continue
                for item in bundle.testcase_index:
                    if cell.lava_test_id is not None:
                        match = item.get("lava_test_id") == cell.lava_test_id
                    else:
                        match = plain(str(item.get("name", ""))).casefold() == plain(cell.test_name).casefold()
                    if match and (not cell.lava_job_id or jid == cell.lava_job_id):
                        matches.append((jid, item))
            unique = {(jid, item.get("lava_suite_id"), item.get("lava_test_id")) for jid, item in matches}
            if len(unique) == 1:
                jid, suite_id, test_id = next(iter(unique))
                cell.lava_job_id = jid
                cell.lava_suite_id = suite_id
                cell.lava_test_id = test_id
                cell.lava_url = f"https://lava.infra.foundries.io/results/testcase/{test_id}" if test_id else cell.lava_url
                used.add(jid)
                resolved_count += 1
            elif cell.lava_job_id and cell.lava_url and cell.lava_test_id is None:
                # A job-level URL (common for boot) is valid even without a testcase ID.
                used.add(cell.lava_job_id)
            elif cell.result not in {"na", "skip"}:
                # Preserve a valid source link when only the job/suite mapping
                # could not be verified. Use the sentinel only when the matrix
                # supplied no LAVA URL at all.
                if not cell.lava_url:
                    cell.lava_url = "unresolved"
                if matches:
                    cell.unresolved_reason = f"ambiguous candidate matches in jobs {sorted({jid for jid, _ in matches})}"
                else:
                    unavailable = [jid for jid in sorted(candidates)
                                   if jid not in jobs or jobs[jid].error]
                    if unavailable:
                        cell.unresolved_reason = f"could not verify candidate LAVA job(s) {unavailable}"
                    elif candidates:
                        cell.unresolved_reason = f"no matching testcase in candidate job(s) {sorted(candidates)}"
                    else:
                        cell.unresolved_reason = "no candidate jobs listed for target"
                unresolved_count += 1
                details.append({"test_name": cell.test_name, "target": cell.target,
                                "distro": distro.distro, "reason": cell.unresolved_reason,
                                "candidate_job_ids": sorted(candidates)})
    return {"cells": sum(len(d.cells) for d in distros), "resolved": resolved_count,
            "unresolved": unresolved_count, "used_job_ids": used, "unresolved_details": details}


def _logs_only(args, settings: Settings, output: RunOutput) -> int:
    store = Store(args.backend, settings)
    store.ensure_schema(allow_migration=False)
    tracker = tracker_for(store, getattr(args, "sync_tracking", None), output.logger)
    output.tracker = tracker
    counters: dict = {"runs_synced": 0, "prs_synced": 0, "tables_synced": 0, "jobs_triaged": 0}
    tracker.start(args.start_date, args.end_date)
    try:
        code = _logs_only_work(args, settings, output, store, tracker, counters)
    except BaseException as exc:
        tracker.finish("error", counters, "{}: {}".format(type(exc).__name__, exc))
        raise
    written = int(counters.pop("_written", 0))
    errors = int(counters.pop("_errors", 0))
    # logs-only writes no workflow_run, pull_request, or distro_table rows, so
    # the four counters stay at zero; the job tally goes in the step detail
    # instead of being forced into a column that means something else.
    tracker.finish("ok" if not errors else "error", counters,
                   None if not errors else "{} job(s) failed".format(errors),
                   detail="Qt log backfill complete - {} job(s) written".format(written))
    return code


def _logs_only_work(args, settings: Settings, output: RunOutput, store: Store,
                    tracker: SyncTracker, counters: dict) -> int:
    # Three nodes at most in this mode, so progress is coarse by nature.
    tracker.total(3)
    if args.manifest:
        with output.node("N1_read_JSON_manifest") as node:
            manifest_jobs = _jobs_from_manifest(args.manifest)
            selected_run_ids = sorted(manifest_jobs)
            node["counts"] = {"runs": len(selected_run_ids), "jobs": len({j for x in manifest_jobs.values() for j in x})}
    elif args.all_pending:
        selected_run_ids = []
        manifest_jobs = None
    elif args.workflow_id is not None:
        selected_run_ids = [args.workflow_id]
        manifest_jobs = None
    else:
        selected_run_ids = store.workflow_ids(args.start_date, args.end_date)
        manifest_jobs = None
    with output.node("N2_select_unlogged_jobs") as node:
        if args.all_pending:
            work = store.pending_log_jobs()
        else:
            work = store.pending_log_jobs(selected_run_ids)
        if manifest_jobs is not None:
            allowed = {jid for rows in manifest_jobs.values() for jid in rows}
            work = {jid: names for jid, names in work.items() if jid in allowed}
            # Use DB testcase names as authority and manifest names as supplemental review context.
            for names in work.values():
                names[:] = sorted(set(names))
        contexts = store.job_context(list(work))
        node["counts"] = {"jobs_pending": len(work), "runs_selected": len(selected_run_ids)}
    tracker.dates(args.start_date, args.end_date)
    if not work:
        output.event("no_pending_logs", None)
        output.finish(mode="logs-only", backend=args.backend, jobs=0)
        return 0
    settings.require_lava()
    lava = LavaClient(settings)
    completed = errors = skipped = skipped_boot_only = 0
    with output.node("N3_fetch_and_store_Qt_logs") as node:
        # Log fetching, so it uses the log pool rather than the metadata pool.
        with ThreadPoolExecutor(max_workers=settings.lava_log_workers) as pool:
            futures = {}
            for jid, testcases in work.items():
                context = contexts.get(jid, {})
                futures[pool.submit(_logs_only_one, lava, jid, context, testcases)] = jid
            for future in as_completed(futures):
                jid = futures[future]
                try:
                    payload, fetched = future.result()
                    if not fetched and payload["job_status"] == "complete":
                        skipped_boot_only += 1
                except Exception as exc:
                    payload = error_log_payload(contexts.get(jid, {}).get("status"), exc)
                try:
                    inserted = store.persist_log_job(jid, payload)
                    if inserted:
                        completed += 1
                        if payload["fetch_status"] == "error":
                            errors += 1
                    else:
                        skipped += 1
                        output.event("already_log_processed", None, job_id=jid)
                except Exception as exc:
                    errors += 1
                    output.failure(0, "logs-only", "qt_log_store_error", "N3_fetch_and_store_Qt_logs", str(exc), job_id=jid)
        node["counts"] = {"jobs_selected": len(work), "written": completed, "skipped": skipped,
                          "errors": errors, "logs_skipped_boot_only": skipped_boot_only,
                          "workers": settings.lava_log_workers}
    counters["_written"] = completed
    counters["_errors"] = errors
    output.finish(mode="logs-only", backend=args.backend, jobs_selected=len(work),
                  jobs_written=completed, jobs_skipped=skipped, errors=errors,
                  logs_skipped_boot_only=skipped_boot_only,
                  lava_log_workers=settings.lava_log_workers)
    return 1 if errors else 0


def _logs_only_one(lava: LavaClient, job_id: int, context: dict,
                   testcases: list[str]) -> tuple[dict, bool]:
    """Build one job's log rows; the flag reports whether the body was fetched."""
    status = context.get("status")
    if not status:
        context = lava.fetch_log_context(job_id)
        status = context.get("status")
    if not needs_raw_log(status, testcases):
        return build_log_rows(job_id, context, testcases, ""), False
    text = lava.fetch_log(job_id)
    return build_log_rows(job_id, context, testcases, text), True


def _jobs_from_manifest(path: Path) -> dict[int, set[int]]:
    files = []
    if path.is_dir():
        files = list(path.glob("workflow_*.json"))
    elif path.name == "manifest.json":
        data = json.loads(path.read_text(encoding="utf-8"))
        for relative in data.get("json_files", []):
            files.append(path.parent / relative)
    else:
        files = [path]
    result: dict[int, set[int]] = {}
    for file in files:
        if not file.exists():
            continue
        data = json.loads(file.read_text(encoding="utf-8"))
        run_id = int((data.get("workflow") or {}).get("run_id", 0))
        if not run_id:
            continue
        for distro in data.get("distros", []):
            for cell in distro.get("cells", []):
                if cell.get("lava_job_id") is not None:
                    result.setdefault(run_id, set()).add(int(cell["lava_job_id"]))
    return result


def _cleanup(args, settings: Settings, output: RunOutput) -> int:
    store = Store(args.backend, settings)
    with output.node("N0_cleanup_preflight") as node:
        schema_ready = store.cleanup_preflight()
        if not schema_ready:
            run_ids = []
        elif args.workflow_id is not None:
            run_ids = [args.workflow_id]
        else:
            run_ids = store.workflow_ids(args.start_date, args.end_date)
        node["counts"] = {"selected_workflows": len(run_ids), "schema_ready": schema_ready}
    with output.node("N1_cleanup_dry_run") as node:
        preview = store.cleanup_preview(run_ids)
        node["counts"] = preview.get("delete_counts", {})
        node["blocked_runs_by_axiom_fk"] = preview.get("blocked_runs_by_axiom_fk", [])
        node["retained_jobs"] = preview.get("retained_jobs", [])
    output.manifest["cleanup_preview"] = preview
    if not args.confirm_delete:
        output.event("cleanup_dry_run_only", None, run_ids=run_ids,
                     blocked_runs=preview.get("blocked_runs_by_axiom_fk", []))
        output.finish(mode="cleanup", backend=args.backend, executed=False)
        return 0
    with output.node("N2_execute_confirmed_cleanup") as node:
        result = store.execute_cleanup(preview)
        node["counts"] = result.get("deleted_run_ids", [])
        node["result"] = result
    output.finish(mode="cleanup", backend=args.backend, executed=result.get("deleted", False), cleanup=result)
    return 0


def _node(output: RunOutput, run_trace: list[dict], name: str, run_id: int):
    class Capture:
        def __enter__(self):
            self.cm = output.node(name, run_id)
            self.entry = self.cm.__enter__()
            return self.entry
        def __exit__(self, typ, value, traceback):
            try:
                return self.cm.__exit__(typ, value, traceback)
            finally:
                run_trace.append(dict(self.entry))
    return Capture()


def _run_day(run: dict) -> str:
    """The Asia/Kolkata day a run belongs to.

    Only used when no explicit range was given, to label a --workflow-id run in
    the tracking tables. created_at is UTC, so slicing its first ten characters
    named the previous day for anything triggered before 05:30 IST.
    """
    return ist_day(run.get("created_at"))


def _workflow_file(run: dict) -> str:
    explicit = run.get("_workflow_file")
    if explicit:
        return str(explicit)
    path = str(run.get("path", ""))
    name = path.split("/")[-1].split("@", 1)[0]
    return name or "test-pr.yml"


def _safe_run(run: dict) -> dict:
    return {key: value for key, value in run.items() if "token" not in key.casefold() and "authorization" not in key.casefold()}


def _count_by(items: list[dict], key: str) -> dict[str, int]:
    out = {}
    for item in items:
        value = str(item.get(key, "unknown"))
        out[value] = out.get(value, 0) + 1
    return out

