# QLI Data Fetcher

Standalone ingestion package. It does not import the old scheduler or `trackPR`; those projects remain unchanged.

## Setup

```powershell
cd QLI_DATA_FETCHER
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Fill GITHUB_TOKEN, LAVA_USERNAME, and LAVA_TOKEN in .env.
```

The local staging database defaults to `data/qli_data_fetcher.sqlite3`. `.env`, local databases, and output folders are git-ignored.

A staging database created before the timestamp change keeps its old column defaults: SQLite cannot alter a default in place, and `CREATE TABLE IF NOT EXISTS` leaves an existing table alone. Missing *columns* are added automatically, but the bookkeeping defaults (`synced_at`, `fetched_at`, and `sync_log.started_at` in a file whose `sync_log` predates this change) stay at SQLite's UTC `CURRENT_TIMESTAMP` until the file is recreated. Delete `data/qli_data_fetcher.sqlite3` and re-ingest if you want staging bookkeeping to read IST like production does. The timestamps that carry data — `created_at`, `run_started_at`, `updated_at` — are written by the fetcher itself and are correct either way. TLS verification is enabled by default; set `LAVA_SSL_VERIFY=false` only when necessary for the local certificate environment.

For temporary GitHub access through the GitHub CLI, set `GITHUB_AUTH_MODE=gh` in `.env`. Verify the saved login with `gh api user --jq .login` (PowerShell: leave `.login` unquoted). A workflow-run metadata request alone is not an authentication check: run metadata and artifact listings can be public, while downloading the Actions summary ZIP requires valid GitHub credentials. The account/token must also have permission to read Actions artifacts. This mode invokes `gh api` directly and ignores `GH_TOKEN`/`GITHUB_TOKEN` from the fetcher environment so they cannot override the CLI's saved login. Re-authenticate with `gh auth login --hostname github.com --git-protocol https --web` if the identity check fails. If the identity request still returns 401, clear stale token variables from the current PowerShell session before retrying:

```powershell
Remove-Item Env:GH_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:GITHUB_TOKEN -ErrorAction SilentlyContinue
gh auth login --hostname github.com --git-protocol https --web
gh api user --jq .login
```

Switch to `GITHUB_AUTH_MODE=token` and set `GITHUB_TOKEN` once the reviewed PAT is ready. TLS verification remains enabled.

## Concurrency

Three independent thread pools, sized by three environment variables. Leave them blank to use the measured defaults.

| Variable | Pool | Default | Ceiling |
|---|---|---|---|
| `MAX_WORKERS_LAVA` | LAVA job metadata (`N5_parallel_LAVA_XMLRPC_enrichment`, and the matching step in `logs-only`) | 16 | 64 |
| `MAX_WORKERS_LAVA_LOGS` | Qt log download (`N8_fetch_Qt_logs`, `N3_fetch_and_store_Qt_logs`) | 16 | 64 |
| `MAX_WORKERS_GITHUB` | PR resolution (`N2_resolve_PR_associations`) | 8 | 16 |

Workers block on sockets rather than using cores, so none of these is bounded by the local core count. The LAVA pools are limited by the LAVA API; the GitHub pool is limited by GitHub's rate limits, whose secondary limits punish high concurrency, hence the much lower ceiling.

Both LAVA pools scale with concurrency. An earlier version of this file claimed log fetching was bandwidth-bound and got *worse* past 8 workers; that was wrong. The measured regression was GIL contention on parsing a multi-megabyte log with PyYAML's pure-Python loader, not a saturated link. `parsing.yaml_load` now uses libyaml's C loader, which is about 8.5× faster on the same input and compares equal. Measured over 24 jobs through the real log-fetch path:

| | Wall | Jobs/s | Median per job |
|---|---|---|---|
| Pure-Python loader, 8 workers | 54.4 s | 0.44 | 14.84 s |
| libyaml loader, 8 workers | 11.1 s | 2.16 | 2.93 s |
| libyaml loader, 16 workers | 8.5 s | 2.84 | 3.96 s |

Network time alone is flat at about 2.5 s per job and scales 9.2× from 1 to 16 workers, which is what rules bandwidth out. Metadata is many small XML-RPC round trips and its knee sits near 16: on 30 jobs, 32 workers saved only 0.4 s over 16.

Log downloads are also skipped outright for jobs whose log body is never read — a `complete` job whose only testcase is `boot` gets a fixed placeholder row, and a job in any other state produces no rows at all. Roughly a quarter of jobs are boot-only. `report.html` shows the count as *log downloads skipped (boot-only jobs)*, alongside the worker count each step used.

Lower any value if the upstream API starts refusing or timing out requests.

## Modes

| Mode | What it does | Writes to a database |
|---|---|---|
| `json` (default) | Preview structured workflow/matrix/LAVA data. No raw Qt logs. | No |
| `ingest` | Full ingestion, including Qt logs. | Yes |
| `logs-only` | Fetch only the Qt logs missing for already-ingested jobs. | Yes (`qt_job_log_status` and log rows) |
| `cleanup` | Delete previously ingested runs. Dry run unless confirmed. | Yes, when confirmed |
| `report` | Re-render `report.html` for runs that already exist. Reads nothing but the output folder. | No |

## Flag reference

Flags grouped by what they are for. Defaults in brackets.

| Group | Flag | Meaning |
|---|---|---|
| **Mode** | `--mode json \| ingest \| logs-only \| cleanup \| report` | What to do \[`json`\] |
| | `--export-json` | In `ingest` only: also write `workflow_<id>.json` before the DB transaction |
| **What to process** | `--workflow-id <id>` | One GitHub workflow run |
| | `--start-date YYYY-MM-DD` + `--end-date YYYY-MM-DD` | Inclusive date range in Asia/Kolkata — `00:00:00+05:30` on the first day through `23:59:59+05:30` on the last. Both or neither. See *Date ranges are Asia/Kolkata days* |
| | `--all-pending` | `logs-only` only: every DB job with no `qt_job_log_status` row |
| | `--manifest <path>` | `logs-only`: a prior run directory or `workflow_<id>.json`. `report`: a run directory, a `manifest.json`, or the folder holding several run directories |
| **Where to write** | `--backend sqlite \| mysql` | Destination database \[`sqlite`\] |
| **Safety confirmations** | `--confirm-mysql-write` | Required for `ingest`/`logs-only` against MySQL |
| | `--confirm-delete` | Executes `cleanup`; without it cleanup only reports counts |
| | `--confirm-mysql-delete` | Additionally required to execute `cleanup` against MySQL |
| **Run tracking** | `--sync-tracking auto \| manual \| scheduled \| off` | Which table records this run \[`auto`\]. See *Run tracking* below |
| **Schema** | `--allow-schema-migration` | Permits the one DDL this tool can issue: adding `test_result.known_issue_url` when the destination lacks it. Off by default |
| **Extra output** | `--no-report` | Skip writing `report.html` at the end of the run |
| | `--output-dir <path>` | Where run directories are created \[`output/`\] |
| **Environment** | `--env-file <path>` | Settings file to load \[`.env`\] |

`--workflow-id` and `--all-pending` are mutually exclusive at the argparse level, so combining them fails before any validation message below.

## Selector matrix

Each mode accepts a fixed set of selectors, and all but `report` need exactly one.

| Mode | `--workflow-id` | date range | `--all-pending` | `--manifest` | How many |
|---|---|---|---|---|---|
| `json` | yes | yes | no | no | exactly one |
| `ingest` | yes | yes | no | no | exactly one |
| `logs-only` | yes | yes | yes | yes | exactly one |
| `cleanup` | yes | yes | no | no | exactly one |
| `report` | no | no | no | yes | `--manifest` only |

## Date ranges are Asia/Kolkata days

A range is the IST days it names, from `00:00:00+05:30` on `--start-date` to
`23:59:59+05:30` on `--end-date`. GitHub and LAVA both report UTC, so a run
created `2026-12-01T03:59:15+05:30` carries the upstream timestamp
`2026-11-30T22:29:15Z` — and it belongs to `--start-date 2026-12-01`, not to
`2026-11-30`, even though its UTC text says otherwise. The same holds at the
other edge: a run created `2026-11-29T00:39:35+05:30` is in a range beginning
`2026-11-29`, though upstream it reads `2026-11-28T19:09:35Z`.

The window is sent to GitHub as explicit instants rather than as bare dates,
because GitHub's `created` filter reads a bare `YYYY-MM-DD` as a *UTC* day.
That is what keeps the selected set aligned with `substr(created_at,1,10)` over
the IST strings actually stored in the database, which is how `cleanup` and
`logs-only` ranges have always selected. One request therefore covers one day
with no overlap and no gap, and a range re-run later selects the same runs.

## Examples

Every line below is a valid combination. `--backend sqlite`, `--output-dir output`, and `--env-file .env` are the defaults and may be omitted; they are spelled out where they matter.

### Preview — `--mode json`

```powershell
# One workflow run, structured data only, no DB write and no Qt logs.
python -m qli_data_fetcher --mode json --workflow-id 42553063114

# A date range.
python -m qli_data_fetcher --mode json --start-date 2026-11-01 --end-date 2026-11-10

# Put the run directory somewhere other than output/.
python -m qli_data_fetcher --mode json --workflow-id 42553063114 --output-dir D:\qli-runs

# Use a different settings file (separate token or destination).
python -m qli_data_fetcher --mode json --workflow-id 42553063114 --env-file .env.staging

# Skip report.html for this run.
python -m qli_data_fetcher --mode json --start-date 2026-11-01 --end-date 2026-11-10 --no-report
```

`--backend` is accepted in `json` mode but unused: nothing is written to a database.

### Ingest to SQLite — `--mode ingest --backend sqlite`

```powershell
# One run, DB write only.
python -m qli_data_fetcher --mode ingest --backend sqlite --workflow-id 42553063114

# A date range.
python -m qli_data_fetcher --mode ingest --backend sqlite --start-date 2026-11-23 --end-date 2026-11-24

# Also keep the JSON snapshot, written before the DB transaction.
python -m qli_data_fetcher --mode ingest --backend sqlite --workflow-id 42553063114 --export-json
python -m qli_data_fetcher --mode ingest --backend sqlite --start-date 2026-11-23 --end-date 2026-11-24 --export-json

# No report.html.
python -m qli_data_fetcher --mode ingest --backend sqlite --workflow-id 42553063114 --no-report
```

### Ingest to MySQL — `--mode ingest --backend mysql`

Refetches source data and skips any run ID already present. Omitting `--confirm-mysql-write` is a hard argument error, not a silent no-op.

```powershell
# One run.
python -m qli_data_fetcher --mode ingest --backend mysql --workflow-id 42553063114 --confirm-mysql-write

# A date range.
python -m qli_data_fetcher --mode ingest --backend mysql --start-date 2026-11-23 --end-date 2026-11-24 --confirm-mysql-write

# With the JSON snapshot as well.
python -m qli_data_fetcher --mode ingest --backend mysql --workflow-id 42553063114 --confirm-mysql-write --export-json

# Record nothing in either tracking table (a throwaway re-run).
python -m qli_data_fetcher --mode ingest --backend mysql --workflow-id 42553063114 --confirm-mysql-write --sync-tracking off

# One-off: add test_result.known_issue_url to the destination. Issues DDL
# against a 1.3M-row table; everything else runs fine without it.
python -m qli_data_fetcher --mode ingest --backend mysql --workflow-id 42553063114 --confirm-mysql-write --allow-schema-migration
```

### Logs only — `--mode logs-only`

Fills in Qt logs for jobs already in the destination. Existing `qt_job_log_status` rows — including error rows — are skipped.

```powershell
# All four selectors, against SQLite.
python -m qli_data_fetcher --mode logs-only --backend sqlite --workflow-id 42553063114
python -m qli_data_fetcher --mode logs-only --backend sqlite --start-date 2026-11-23 --end-date 2026-11-24
python -m qli_data_fetcher --mode logs-only --backend sqlite --all-pending
python -m qli_data_fetcher --mode logs-only --backend sqlite --manifest output\20261126T154025+0530

# --manifest also accepts a single exported snapshot.
python -m qli_data_fetcher --mode logs-only --backend sqlite --manifest output\20261126T154025+0530\workflow_42553063114.json

# Against MySQL, each selector needs the write confirmation.
python -m qli_data_fetcher --mode logs-only --backend mysql --all-pending --confirm-mysql-write
python -m qli_data_fetcher --mode logs-only --backend mysql --workflow-id 42553063114 --confirm-mysql-write
```

### Cleanup — `--mode cleanup`

A dry run by default. Review the per-table counts, blocked runs, and retained shared jobs before confirming.

```powershell
# SQLite dry run, by id and by range.
python -m qli_data_fetcher --mode cleanup --backend sqlite --workflow-id 42553063114
python -m qli_data_fetcher --mode cleanup --backend sqlite --start-date 2026-11-01 --end-date 2026-11-05

# SQLite, execute.
python -m qli_data_fetcher --mode cleanup --backend sqlite --workflow-id 42553063114 --confirm-delete

# MySQL dry run needs no confirmation: nothing is deleted.
python -m qli_data_fetcher --mode cleanup --backend mysql --workflow-id 42553063114

# MySQL, execute: both confirmations are required.
python -m qli_data_fetcher --mode cleanup --backend mysql --workflow-id 42553063114 --confirm-delete --confirm-mysql-delete
```

Cleanup leaves `sync_log`, `sync_progress`, `test_analysis`, and `premerge_axiom_result` untouched. Runs referenced by existing `premerge_axiom_result` rows and jobs referenced by `test_analysis` or another workflow are retained and reported.

### Report — `--mode report`

Re-renders `report.html` from files a run already wrote. No settings, no credentials, no database, and no new run directory.

```powershell
# One run directory.
python -m qli_data_fetcher --mode report --manifest output\20261126T154025+0530

# The manifest file itself; the run directory is inferred.
python -m qli_data_fetcher --mode report --manifest output\20261126T154025+0530\manifest.json

# Every run directory under output/.
python -m qli_data_fetcher --mode report --manifest output
```

## Invalid combinations

These fail with exit code 2 before any work starts. The message is quoted so an argument error is recognisable without rereading the validator.

| Combination | Message |
|---|---|
| `--export-json` outside `ingest` | `--export-json is only valid with --mode ingest` |
| Only one of `--start-date` / `--end-date` | `--start-date and --end-date must be supplied together` |
| `--start-date` after `--end-date` | `--start-date must be on or before --end-date` |
| A date that is not `YYYY-MM-DD` | `Invalid date: '2026-13-01'; use YYYY-MM-DD` |
| `--all-pending` or `--manifest` in `json`/`ingest` | `json/ingest modes require --workflow-id or a complete date range` |
| No selector in `json`/`ingest` | `json/ingest mode requires --workflow-id or --start-date and --end-date` |
| Zero or two or more selectors in `logs-only` | `logs-only requires exactly one of --workflow-id, a date range, --all-pending, or --manifest` |
| `--all-pending` or `--manifest` in `cleanup` | `cleanup requires --workflow-id or a complete date range` |
| No selector in `cleanup` | `cleanup requires --workflow-id or --start-date and --end-date` |
| MySQL `ingest`/`logs-only` without the confirmation | `MySQL writes require --confirm-mysql-write` |
| MySQL `cleanup --confirm-delete` without the second confirmation | `Executing MySQL cleanup also requires --confirm-mysql-delete` |
| `report` without `--manifest` | `report mode requires --manifest with a run directory, a manifest.json, or the output folder holding several run directories` |
| `report` with `--workflow-id`, `--all-pending`, or a date range | `report mode takes only --manifest; it re-renders runs that already exist instead of selecting new work` |
| `--workflow-id` together with `--all-pending` | `argument --all-pending: not allowed with argument --workflow-id` |

## Run tracking

Every `ingest` and `logs-only` run opens one row in a tracking table the
dashboard already reads, updates it as the run proceeds, and closes it on every
exit path — success, failure, or crash. Two tables, two audiences:

| `--sync-tracking` | Table | Who writes it |
|---|---|---|
| `manual` | `sync_progress` | A run from somebody's terminal |
| `scheduled` | `sync_log` | The scheduled GitHub Actions run |
| `auto` (default) | whichever of the two applies | `scheduled` if `GITHUB_ACTIONS=true`, otherwise `manual` |
| `off` | neither | Nothing is recorded |

The split is not cosmetic. The live dashboard scheduler derives its next window
from `MAX(sync_log.date_to) - 1 day`, so an ad-hoc backfill of an old range
written to `sync_log` would drag the scheduler backwards over ground it has
already covered. CLI runs therefore stay out of `sync_log` unless you ask for it
explicitly.

`sync_progress` is the table the dashboard polls while a run is in flight. It is
updated through its own autocommit connection — the ingest's own connection sits
in a long transaction per workflow, so progress written through that would stay
invisible until the workflow committed. `current_step` carries the node ordinal
(`N5`), `step_detail` the readable node name, and `progress_pct` stays below 100
until the run actually finishes.

Counters on a finished `sync_log` row: `runs_synced` is runs ingested,
`prs_synced` is PRs resolved, `tables_synced` is distro tables written, and
`jobs_triaged` is always **0** — the fetcher runs no LLM triage, and reporting
anything else there would mislabel the column.

A finished row says `error` only when the run hit failures and ingested
*nothing*. A run that ingested what it could is recorded as a success with the
skip and failure counts in its detail text, because on a normal day most
selected workflow runs carry no PR association at all — a run without one holds
nothing this schema can store, and calling that a failed sync would mark every
tracking row `error`. Per-run outcomes are unaffected: they are in `report.html`
and `failed_corrupted_workflows.jsonl` exactly as before.

Tracking is observability, never a precondition. The tracking tables are probed
rather than required, so a destination missing one of them logs a single
warning and keeps ingesting; the same is true if the tracking write fails
mid-run. `cleanup` opens no tracking row at all, and never deletes one.

## Scheduled ingest

`.github/workflows/scheduled-ingest.yml` runs the fetcher against production
MySQL on a self-hosted runner, with `workflow_dispatch` inputs for backfills and
an `on: schedule` cron that ships **commented out**. GitHub-hosted runners
cannot reach the database host; the GitHub API and LAVA are public, so only the
database write has to be inside the network.

Three prerequisites — a git remote, a registered runner labelled
`self-hosted, linux, apt`, and the repository secrets — are in
[`docs/self-hosted-runner.md`](docs/self-hosted-runner.md). Until they exist the
workflow file does nothing, which is intentional: pushing this repo must not
silently start writing production on a timer. Uncomment the cron as its own
reviewed commit once local runs look right.

## Writing to the original database

`--backend mysql` writes rows that are meant to be indistinguishable from the
dashboard scheduler's own:

- **Timestamps** in the `varchar` columns (`workflow_run.created_at`,
  `run_started_at`, `updated_at`, `pull_request.created_at`, `merged_at`,
  `lava_job.created_at`, `started_at`) are written as
  `2026-11-30T23:55:39+05:30`, the format every other writer of that database
  uses. The offset matters: the dashboard's own converter skips a value that
  already contains `+05:30`, so a value without it gets shifted a second time.
- **The day a run is filed under** is the IST day of its `created_at`, so a
  range selects exactly the runs whose stored `created_at` begins with one of
  the dates in that range. `sync_log`/`sync_progress` `date_from`/`date_to`,
  the `cleanup` and `logs-only` range filters, and the GitHub query all use
  that one definition.
- **Bookkeeping columns** (`synced_at`, `fetched_at`, tracking
  `started_at`/`finished_at`) are left to the server default. MySQL's server
  clock is IST; SQLite's `CURRENT_TIMESTAMP` is UTC, so the staging schema uses
  an explicit IST default instead and the two backends agree.
- **`duration_seconds`** is written only once a run has a `conclusion`. For a
  run still in flight, `updated_at` keeps moving, so any number computed from it
  is wrong the moment it is stored.
- **No DDL by default.** `test_result` in production has no `known_issue_url`
  column and holds over a million rows. Without `--allow-schema-migration` the
  column is dropped from the INSERT statement — not from the row, and no other
  value is affected — and the `N0` node reports
  `known_issue_url: absent - column skipped`. With the flag, one
  `ALTER TABLE test_result ADD COLUMN` is issued.
- **Ingest is insert-only and run-id guarded**, so running concurrently with the
  live scheduler is safe: a collision degrades to `already_ingested`. The
  fetcher writes nothing to `premerge_axiom_result` or `test_analysis`.

## Output

Each invocation creates a timestamped directory under `output/` containing `execution.log`, `manifest.json`, and `report.html`; `failed_corrupted_workflows.jsonl` is added when a workflow/job/cell issue is found. JSON preview mode and `--export-json` write one `workflow_<id>.json` per selected run. The JSON includes structured workflow/matrix/LAVA data and a deferred placeholder for Qt logs; it never contains raw log text.

`report.html` tracks the run step by step: what each step was for, whether it succeeded, how long it took, what it selected, what it skipped and why, what it wrote, and what went wrong. It is a single self-contained file — no network, no dependency, no server — so double-clicking it works offline. Large tables are capped for display, and every cap is listed on the page; the full uncapped data stays in `manifest.json`, `failed_corrupted_workflows.jsonl`, and `workflow_<id>.json`. Pass `--no-report` to skip it, or re-render it later with `--mode report`.

The runner is insert-only at the workflow level. If `workflow_run.run_id` already exists in the selected destination, it logs `already_ingested` and skips the run without fetching its artifacts/LAVA details or overwriting rows. Existing `qt_job_log_status` rows—including errors—are also skipped in logs-only mode.

## Unfinished workflow runs

Selection drops any GitHub run that has no `conclusion` yet — queued, in progress,
or waiting. It is counted as `in_progress` on the `N1_select_workflows` step,
recorded as a `skipped_in_progress` event, and listed under "Skipped & filtered"
in `report.html`. The same filter applies in `--mode json`, so a preview selects
exactly what an ingest of the same window would, and to `--workflow-id`, which
then selects nothing and exits 0.

This is a consequence of the insert-only run-id guard rather than a preference:
a run stored mid-flight would keep its partial matrix forever, because the next
pass over the same window would see the run id and skip it. Leaving it
unselected is what lets a later run pick it up complete — no extra step is
needed, just a run whose window still covers that date. Cancelled, failed and
timed-out runs *are* finished, and are ingested like any other.

