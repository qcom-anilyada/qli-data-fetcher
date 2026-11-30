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

The local staging database defaults to `data/qli_data_fetcher.sqlite3`. `.env`, local databases, and output folders are git-ignored. TLS verification is enabled by default; set `LAVA_SSL_VERIFY=false` only when necessary for the local certificate environment.

For temporary GitHub access through the GitHub CLI, set `GITHUB_AUTH_MODE=gh` in `.env`. Verify the saved login with `gh api user --jq .login` (PowerShell: leave `.login` unquoted). A workflow-run metadata request alone is not an authentication check: run metadata and artifact listings can be public, while downloading the Actions summary ZIP requires valid GitHub credentials. The account/token must also have permission to read Actions artifacts. This mode invokes `gh api` directly and ignores `GH_TOKEN`/`GITHUB_TOKEN` from the fetcher environment so they cannot override the CLI's saved login. Re-authenticate with `gh auth login --hostname github.com --git-protocol https --web` if the identity check fails. If the identity request still returns 401, clear stale token variables from the current PowerShell session before retrying:

```powershell
Remove-Item Env:GH_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:GITHUB_TOKEN -ErrorAction SilentlyContinue
gh auth login --hostname github.com --git-protocol https --web
gh api user --jq .login
```

Switch to `GITHUB_AUTH_MODE=token` and set `GITHUB_TOKEN` once the reviewed PAT is ready. TLS verification remains enabled.

## LAVA concurrency

Two independent thread pools talk to LAVA, sized by two environment variables. Leave both blank to use the measured defaults. Both are clamped to `1..64`.

| Variable | Pool | Default | Scales with concurrency |
|---|---|---|---|
| `MAX_WORKERS_LAVA` | Job metadata (`N5_fetch_LAVA_data`, and the matching step in `logs-only`) | 16 | Yes — latency-bound |
| `MAX_WORKERS_LAVA_LOGS` | Qt log download (`N8_fetch_Qt_logs`) | 8 | No — bandwidth-bound |

Workers block on sockets rather than using cores, so neither is bounded by the local core count; the LAVA API and the network link are the limits. Measured on one 130-job workflow:

| Workers | Metadata | Qt logs |
|---|---|---|
| 8 | 32.8 s | 142 s |
| 16 | 18.7 s | 171 s |
| 32 | 16.6 s | not measured |

Metadata is many small XML-RPC round trips, so concurrency hides the latency and the knee sits near 16; past that, gains are under 15% while per-job latency triples. Log download moves large payloads over one link, so extra workers only divide the same bandwidth — at 16 workers the per-job median went from 8.8 s to 22.7 s and the total got worse. Raise `MAX_WORKERS_LAVA_LOGS` only if you measure a gain on your own link. Each step publishes the worker count it used in `report.html`, so a change is visible in the next run report.

Lower either value if the LAVA API starts refusing or timing out requests.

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
| | `--start-date YYYY-MM-DD` + `--end-date YYYY-MM-DD` | Inclusive date range in Asia/Kolkata. Both or neither |
| | `--all-pending` | `logs-only` only: every DB job with no `qt_job_log_status` row |
| | `--manifest <path>` | `logs-only`: a prior run directory or `workflow_<id>.json`. `report`: a run directory, a `manifest.json`, or the folder holding several run directories |
| **Where to write** | `--backend sqlite \| mysql` | Destination database \[`sqlite`\] |
| **Safety confirmations** | `--confirm-mysql-write` | Required for `ingest`/`logs-only` against MySQL |
| | `--confirm-delete` | Executes `cleanup`; without it cleanup only reports counts |
| | `--confirm-mysql-delete` | Additionally required to execute `cleanup` against MySQL |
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

Cleanup leaves `sync_log`, `test_analysis`, and `premerge_axiom_result` untouched. Runs referenced by existing `premerge_axiom_result` rows and jobs referenced by `test_analysis` or another workflow are retained and reported.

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

## Output

Each invocation creates a timestamped directory under `output/` containing `execution.log`, `manifest.json`, and `report.html`; `failed_corrupted_workflows.jsonl` is added when a workflow/job/cell issue is found. JSON preview mode and `--export-json` write one `workflow_<id>.json` per selected run. The JSON includes structured workflow/matrix/LAVA data and a deferred placeholder for Qt logs; it never contains raw log text.

`report.html` tracks the run step by step: what each step was for, whether it succeeded, how long it took, what it selected, what it skipped and why, what it wrote, and what went wrong. It is a single self-contained file — no network, no dependency, no server — so double-clicking it works offline. Large tables are capped for display, and every cap is listed on the page; the full uncapped data stays in `manifest.json`, `failed_corrupted_workflows.jsonl`, and `workflow_<id>.json`. Pass `--no-report` to skip it, or re-render it later with `--mode report`.

The runner is insert-only at the workflow level. If `workflow_run.run_id` already exists in the selected destination, it logs `already_ingested` and skips the run without fetching its artifacts/LAVA details or overwriting rows. Existing `qt_job_log_status` rows—including errors—are also skipped in logs-only mode.

