# Scheduled ingest in Docker

The `Dockerfile`, `docker-compose.yml`, and `docker/` scripts run the fetcher
against production MySQL on an hourly timer, from a host inside the network
(GitHub-hosted compute cannot reach `DB_HOST`; only the database write has to
be inside the network — the GitHub API and LAVA are public).

## Prerequisites

- A host that can run Docker and reach:
  - `api.github.com` / `objects.githubusercontent.com` (443) — the fetcher's
    GitHub Actions source, `qualcomm-linux/meta-qcom`
  - `lava.infra.foundries.io` (443)
  - `DB_HOST:DB_PORT` — the one connection that must be inside the network
- `.env` populated with real credentials (`GITHUB_TOKEN`, `LAVA_USERNAME`,
  `LAVA_TOKEN`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`).
  It is git-ignored and never baked into the image — `docker-compose.yml`
  loads it with `env_file` at run time.

## Build

```
docker build -t qli-fetcher .
```

## Verify once, by hand, before scheduling anything

`CRON_ENABLED` defaults to unset, which runs the ingest **once** and exits —
the container never starts its cron loop until you've looked at the result.

```
docker compose run --rm qli-fetcher
```

Check before enabling the schedule:

- `output/<timestamp>/report.html` and `manifest.json` for the run look right
- the written rows: a new `sync_log` entry, and a sample `test_result` row
  still has `known_issue_url` populated (the column is already on prod; this
  command does not pass `--allow-schema-migration` and does not need to —
  `storage.ensure_schema` detects an existing column and keeps writing it
  regardless of the flag)

## Run the schedule

```
CRON_ENABLED=true docker compose up -d
docker logs -f qli-fetcher
```

Each tick runs `docker/run-ingest.sh`, which resolves `yesterday`..`today` in
Asia/Kolkata and runs:

```
python -m qli_data_fetcher --mode ingest --backend mysql \
  --confirm-mysql-write --sync-tracking scheduled \
  --start-date "$start" --end-date "$end"
```

`--sync-tracking scheduled` writes `sync_log`, the table the dashboard's
`_smart_date_range` reads (`MAX(date_to) - 1 day`). This container is now the
scheduled writer; anything run from a terminal for a backfill should leave
`--sync-tracking` at its default (`manual`) so it doesn't drag that range
backwards — see `README.md`'s "Run tracking" section.

## Restart behaviour

A container restart kills `supercronic` and starts it fresh — there is no
persisted "last run" ledger, so a missed hour is not backfilled automatically.
That's fine: ingestion is insert-only and run-id guarded (CLAUDE.md invariant
2), so the next tick's normal `yesterday`..`today` window just picks up
whatever that window hasn't ingested yet. A gap in cadence, never duplicate or
lost data.

## Logs and output

`output/` is mounted as a volume (`./output:/app/output`) so each run's
`execution.log`, `manifest.json`, and `report.html` survive container
restarts. Nothing in this repo prunes old run directories — that only grows,
so clear it out periodically by hand.
