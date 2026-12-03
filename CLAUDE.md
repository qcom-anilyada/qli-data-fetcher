# QLI Data Fetcher

Standalone ingester for the QLI dashboard's database. It reads GitHub Actions
pre-merge test runs from `qualcomm-linux/meta-qcom`, enriches them from LAVA over
XML-RPC, and writes the result either to a local SQLite staging file or to the
production MySQL `apt_qli` that the dashboard serves. It exists to replace the
dashboard's own in-process scheduler for bulk and backfill work, so it writes
rows that must be *indistinguishable* from that scheduler's.

`README.md` is the user-facing reference: every flag, every mode, every valid
selector combination, with examples. Do not restate it here — read it.

## Environment

- Python **3.8.1**, at `C:/Python38/python`. Bare `python` on PATH may be a
  different interpreter; always use the explicit path.
- 3.8 means: no `X | Y` annotations at runtime unless the module starts with
  `from __future__ import annotations` (every module here does — keep it),
  no walrus-free restrictions beyond that, no `dict |` merge.
- Tests: `C:/Python38/python -m unittest discover -s tests`. 180 passing as of
  commit `9206890`. Keep that number honest in commit messages.
- `.env` holds real credentials (`GITHUB_TOKEN`, `LAVA_USERNAME`, `LAVA_TOKEN`,
  `DB_HOST`, `DB_USER`, `DB_PASSWORD`). It is git-ignored. Use it; never print
  its contents, and verify with booleans or derived values instead.

## Module map

| Module | Holds |
|---|---|
| `cli.py` | argparse surface and `_validate` (selector rules, date parseability) |
| `config.py` | `Settings.load`, worker ceilings, and the **single** IST helper set: `IST`, `parse_instant`, `ist_bounds`, `ist_day`. Imports only stdlib + dotenv, so everything may import it |
| `pipeline.py` | `execute()` and the N0–N9 node sequence; `_ingest`, `_logs_only`, `_cleanup`; `_is_finished`, `_run_day` |
| `github.py` | REST client, run/artifact/job fetching, `resolve_prs`, `summaries_for_run` |
| `lava.py` | XML-RPC metadata and log fetching, thread-pooled |
| `storage.py` | both backends, DDL, `_ist`, `_duration`, cleanup, `workflow_ids` |
| `synctrack.py` | `sync_log` / `sync_progress` rows, own autocommit connection |
| `runlog.py` | `RunOutput`: run directory, `execution.log`, `manifest.json`, node events |
| `report.py` / `report_html.py` | the report model and its HTML rendering |
| `parsing.py`, `qtlogs.py`, `models.py` | summary parsing, Qt log rows, dataclasses |

`docs/docker-deployment.md` — the hourly cron container: what must exist
(`.env`, reachable `DB_HOST`) and the one-time manual run required before
`CRON_ENABLED=true` starts the schedule. `docs/db-cleanup-date-range.md` — the
hand-run MySQL purge, deliberately not a tool mode.

## Invariants that bite

These are the things that have already caused bugs. Check them before changing
anything near them.

1. **Dates are Asia/Kolkata days, everywhere.** `--start-date`/`--end-date`,
   `sync_*.date_from/date_to`, the cleanup range, and the GitHub query all mean
   the same IST days. GitHub reads a bare `YYYY-MM-DD` in `created` as a **UTC**
   day, so the window must be sent as explicit instants from
   `config.ist_bounds`. Never compare a `[:10]` date prefix of an upstream
   timestamp against one of our dates — that is the exact bug that put 30 wrong
   runs in a window and dropped 24 right ones. Use `parse_instant` and compare
   instants, or `ist_day` and compare days.
2. **Ingestion is insert-only and run-id guarded.** A run already present is
   reported `already_ingested` and nothing is refreshed. So anything stored
   early is stored wrong forever. That is why `_is_finished` drops runs with no
   `conclusion` at selection time instead of ingesting a half-filled matrix.
3. **Varchar timestamps carry the offset**: `2026-11-30T23:55:39+05:30`. The
   dashboard's own `to_ist_str` skips any value containing `+05:30`, so an
   offset-less value gets shifted a second time. `storage._ist` is the only
   writer of that form.
4. **No DDL against production by default.** The one ALTER this tool can issue
   (`test_result.known_issue_url`) needs `--allow-schema-migration`. Without it
   the column is dropped from the INSERT, not from the row. `ensure_schema`
   against MySQL otherwise only *probes*.
5. **`duration_seconds` stays NULL until a run has a `conclusion`** — GitHub
   keeps moving `updated_at` while a run is in flight.
6. **Tracking must never fail a sync.** `synctrack` swallows everything and logs
   one warning. Tracking tables are probed, not in `CORE_MYSQL_TABLES`.
7. **Shared parents are `INSERT IGNORE`** (`pull_request`, `target`, `lava_job`,
   `lava_suite`), so first-seen values persist. `lava_job` is sparse — never
   assume a row exists for a `lava_job_id` named by `test_result`.
8. **`report.py` imports nothing from the package**, on purpose, to stay free of
   an import cycle. It therefore keeps its own `IST` constant. Leave that
   duplication alone.
9. **Cleanup is conditional.** It touches 12 tables, never `sync_log` or
   `sync_progress`. `premerge_axiom_result.run_id` and `test_analysis.job_id`
   are real InnoDB foreign keys (`ON DELETE RESTRICT`) onto `workflow_run` and
   `lava_job`, so a purged run's `premerge_axiom_result` rows, and a purged
   job's `test_analysis` rows, are deleted along with their parent — not
   retained, and not a reason to skip the run/job. Jobs shared with
   out-of-selection runs are still retained whole; `pull_request` and `target`
   are deleted only when orphaned.

## Safety

- MySQL writes need `--confirm-mysql-write`. MySQL deletes need **both**
  `--confirm-delete` and `--confirm-mysql-delete`. Never run a production delete
  without an explicit, specific go-ahead in the conversation, and always show
  the dry-run preview first.
- `--mode json` is the dry run for any new window: same selectors, same
  selection rules, no database touched at all. Prefer it before a MySQL ingest.
- The live dashboard scheduler runs hourly against the same database. Concurrent
  operation is safe (collisions degrade to `already_ingested`), but this tool
  writes nothing to `premerge_axiom_result` or `test_analysis`.
- Scheduled runs write `sync_log`; manual runs write `sync_progress`. Keeping
  backfills out of `sync_log` is what stops the dashboard's `_smart_date_range`
  (`MAX(date_to) - 1 day`) from being dragged backwards.

## Conventions

- Comments explain **why**, not what. The bar: a comment should say something the
  code cannot, usually the failure it prevents or the upstream behaviour it works
  around. Match the density and tone of the file you are editing.
- Test names are sentences about behaviour
  (`test_a_pr_updated_before_utc_midnight_is_still_inside_the_ist_window`), and
  each test module opens with a docstring explaining the defect it guards.
- Node names (`N0_destination_schema_preflight` … `N9_write_workflow_transaction`)
  are part of the manifest, the log and the report. Renaming one breaks the
  report model and its tests.
- New counts on a node need a label in `report.COUNT_LABELS`; new terminal
  statuses need `report.TERMINAL_EVENTS` plus a CSS rule in `report_html.py`,
  because `statusClass` emits the literal status as a class name.

## Cross-repo reference

The live dashboard lives beside this repo at `../qli_dashboard` (`app.py`,
`database.py`, `github_client.py`, `schedulers/scheduler.py`, `k8s/`). Read it
when a question is "what does the existing writer do" — schema truth,
`to_ist_str`, `_smart_date_range`, the singleton deployment. Note that
`qli_dashboard/github_client.py` has the same UTC-naive `created` filter this
repo fixed; it survives only because `_smart_date_range` overlaps a day and runs
hourly.
