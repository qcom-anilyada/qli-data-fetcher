from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import PROJECT_ROOT, Settings
from .pipeline import execute
from .runlog import RunOutput
from .synctrack import MODES


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qli-data-fetcher",
        description="Fetch QLI workflow/LAVA data to JSON, local SQLite, or the configured MySQL DB.",
    )
    p.add_argument("--mode", choices=("json", "ingest", "logs-only", "cleanup", "report"),
                   default="json")
    p.add_argument("--export-json", action="store_true",
                   help="In ingest mode, also save the structured JSON snapshot for each workflow.")
    p.add_argument("--backend", choices=("sqlite", "mysql"), default="sqlite")
    selector = p.add_mutually_exclusive_group()
    selector.add_argument("--workflow-id", type=int)
    selector.add_argument("--all-pending", action="store_true",
                          help="In logs-only mode, select every DB job without a qt_job_log_status row.")
    p.add_argument("--start-date", help="Inclusive date in Asia/Kolkata, YYYY-MM-DD")
    p.add_argument("--end-date", help="Inclusive date in Asia/Kolkata, YYYY-MM-DD")
    p.add_argument("--manifest", type=Path, help="JSON workflow file, JSON manifest, or output folder for logs-only mode")
    p.add_argument("--no-report", action="store_true",
                   help="Skip writing report.html at the end of the run.")
    p.add_argument("--confirm-mysql-write", action="store_true",
                   help="Required for ingestion/log writes against the original MySQL database.")
    p.add_argument("--confirm-delete", action="store_true",
                   help="Execute cleanup; without this flag cleanup only reports counts.")
    p.add_argument("--confirm-mysql-delete", action="store_true",
                   help="Additional confirmation required for MySQL cleanup.")
    p.add_argument("--sync-tracking", choices=MODES, default="auto",
                   help="Which tracking table records this run. manual writes sync_progress, "
                        "scheduled writes sync_log, off writes neither; auto picks scheduled "
                        "only when running inside GitHub Actions.")
    p.add_argument("--allow-schema-migration", action="store_true",
                   help="Permit the one DDL this tool can issue: adding test_result.known_issue_url "
                        "when the destination lacks it. Without this flag the column is omitted "
                        "from inserts and the production schema is left untouched.")
    p.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "output")
    p.add_argument("--env-file", type=Path, default=PROJECT_ROOT / ".env")
    return p


def _validate(args, p: argparse.ArgumentParser) -> None:
    if args.export_json and args.mode != "ingest":
        p.error("--export-json is only valid with --mode ingest")
    has_range = args.start_date is not None or args.end_date is not None
    if has_range and not (args.start_date and args.end_date):
        p.error("--start-date and --end-date must be supplied together")
    if args.start_date and args.end_date and args.start_date > args.end_date:
        p.error("--start-date must be on or before --end-date")
    if args.mode in {"json", "ingest"}:
        if args.all_pending or args.manifest:
            p.error("json/ingest modes require --workflow-id or a complete date range")
        if args.workflow_id is None and not has_range:
            p.error("json/ingest mode requires --workflow-id or --start-date and --end-date")
    elif args.mode == "logs-only":
        selectors = sum((args.workflow_id is not None, has_range, args.all_pending, args.manifest is not None))
        if selectors != 1:
            p.error("logs-only requires exactly one of --workflow-id, a date range, --all-pending, or --manifest")
    elif args.mode == "cleanup":
        if args.all_pending or args.manifest:
            p.error("cleanup requires --workflow-id or a complete date range")
        if args.workflow_id is None and not has_range:
            p.error("cleanup requires --workflow-id or --start-date and --end-date")
    elif args.mode == "report":
        if args.manifest is None:
            p.error("report mode requires --manifest with a run directory, a manifest.json, "
                    "or the output folder holding several run directories")
        if args.workflow_id is not None or args.all_pending or has_range:
            p.error("report mode takes only --manifest; it re-renders runs that already exist "
                    "instead of selecting new work")
    if args.backend == "mysql" and args.mode in {"ingest", "logs-only"} and not args.confirm_mysql_write:
        p.error("MySQL writes require --confirm-mysql-write")
    if args.backend == "mysql" and args.mode == "cleanup" and args.confirm_delete and not args.confirm_mysql_delete:
        p.error("Executing MySQL cleanup also requires --confirm-mysql-delete")
    for value in (args.start_date, args.end_date):
        if value:
            try:
                from datetime import date
                date.fromisoformat(value)
            except ValueError:
                p.error(f"Invalid date: {value!r}; use YYYY-MM-DD")


def main(argv: list[str] | None = None) -> int:
    command = parser()
    args = command.parse_args(argv)
    _validate(args, command)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    # Re-rendering an existing run needs no settings, no credentials and no
    # destination, and must not create an output directory of its own.
    if args.mode == "report":
        from .report import render_report_tree, resolve_run_dir
        try:
            for path in render_report_tree(resolve_run_dir(args.manifest)):
                print(f"Report written: {path}")
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    try:
        settings = Settings.load(args.env_file)
        output = RunOutput(args.output_dir)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    output.report_enabled = not args.no_report
    try:
        return execute(args, settings, output)
    except KeyboardInterrupt:
        output.event("interrupted", None)
        output.finish(mode=args.mode, backend=args.backend, interrupted=True)
        return 130
    except Exception as exc:
        output.logger.exception("Execution failed: %s", exc)
        output.finish(mode=args.mode, backend=args.backend, error=f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        output.close()

