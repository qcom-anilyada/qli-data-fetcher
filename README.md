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

## Modes

Preview structured data without fetching raw LAVA logs or writing to a DB:

```powershell
python -m qli_data_fetcher --mode json --workflow-id 42553063114
python -m qli_data_fetcher --mode json --start-date 2026-11-01 --end-date 2026-11-10
```

Test full ingestion locally, including real SQLite writes and Qt logs:

```powershell
python -m qli_data_fetcher --mode ingest --backend sqlite --workflow-id 42553063114
# Also save the structured JSON snapshot before the database transaction:
python -m qli_data_fetcher --mode ingest --backend sqlite --workflow-id 42553063114 --export-json
```

Use `--mode json` for preview-only output, `--mode ingest --export-json` for both a JSON snapshot and destination writes, or `--mode ingest` alone for database-only ingestion.

For the original MySQL database, refetch source data and skip any run IDs already present. MySQL writes require an explicit confirmation:

```powershell
python -m qli_data_fetcher --mode ingest --backend mysql --workflow-id 42553063114 --confirm-mysql-write
```

Fetch only missing Qt logs for already-ingested runs, a date range, all pending jobs, or a prior JSON export:

```powershell
python -m qli_data_fetcher --mode logs-only --backend sqlite --workflow-id 42553063114
python -m qli_data_fetcher --mode logs-only --backend sqlite --all-pending
python -m qli_data_fetcher --mode logs-only --backend sqlite --manifest output\<timestamp>
```

Cleanup is a dry run by default. Review its per-table counts, blocked runs, and retained shared jobs before confirming:

```powershell
python -m qli_data_fetcher --mode cleanup --backend sqlite --start-date 2026-11-01 --end-date 2026-11-05
python -m qli_data_fetcher --mode cleanup --backend sqlite --workflow-id 42553063114 --confirm-delete
```

MySQL cleanup additionally requires `--confirm-mysql-delete`. Cleanup leaves `sync_log`, `test_analysis`, and `premerge_axiom_result` untouched. Runs referenced by existing `premerge_axiom_result` rows and jobs referenced by `test_analysis` or another workflow are retained and reported.

## Output

Each invocation creates a timestamped directory under `output/` containing `execution.log` and `manifest.json`; `failed_corrupted_workflows.jsonl` is added when a workflow/job/cell issue is found. JSON preview mode and `--export-json` write one `workflow_<id>.json` per selected run. The JSON includes structured workflow/matrix/LAVA data and a deferred placeholder for Qt logs; it never contains raw log text.

The runner is insert-only at the workflow level. If `workflow_run.run_id` already exists in the selected destination, it logs `already_ingested` and skips the run without fetching its artifacts/LAVA details or overwriting rows. Existing `qt_job_log_status` rows—including errors—are also skipped in logs-only mode.

