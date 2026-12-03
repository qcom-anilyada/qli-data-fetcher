#!/bin/sh
set -eu

# Dates are Asia/Kolkata days everywhere in this tool (CLAUDE.md invariant 1).
# yesterday..today, not just today, because a workflow that started late
# yesterday IST only finishes inside today's window - the same reasoning the
# removed GHA workflow used.
start=$(TZ=Asia/Kolkata date -d 'yesterday' +%F)
end=$(TZ=Asia/Kolkata date +%F)

echo "Ingesting $start .. $end (Asia/Kolkata)"

exec python -m qli_data_fetcher \
    --mode ingest \
    --backend mysql \
    --confirm-mysql-write \
    --sync-tracking scheduled \
    --start-date "$start" \
    --end-date "$end"
